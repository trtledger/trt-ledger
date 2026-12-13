#!/usr/bin/env python3
"""Build the state and city pages search engines index (trtledger.com/trt/...).

Inputs:  data.json (online clinics, chains), clinics/*.json (in-person directory)
Writes:  trt/index.html                      every state
         trt/<state>/index.html              online options + in-person clinics by city
         trt/<state>/<city>/index.html       cities with a TRT or hormone clinic, or 8+ listings
         sitemap.xml, robots.txt
         index.html                          the "Browse by state" links (between markers)
Every number on a page is computed from the same data the main site uses, with the same
first-year cost formula and default assumptions, so the pages and the site always agree.
Usage: python3 pipeline/build_pages.py        (SITE_URL env sets canonical URLs)
"""
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import shutil
import warnings
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "trt"
SITE = os.environ.get("SITE_URL", "https://trtledger.com").rstrip("/")
NEARBY_MILES = 30
ASSUME = {"medCost": 40, "labCost": 150, "labsPerYear": 4}   # the site's default assumptions
NAMES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
         "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
         "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
         "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
         "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
         "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
         "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
         "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
         "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
         "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming"}
CAT_ORDER = ["trt", "hormone", "urology", "endocrinology"]
CAT_HEAD = {"trt": "TRT and men's health clinics", "hormone": "Hormone clinics",
            "urology": "Urologists", "endocrinology": "Endocrinologists"}
CAT_SHORT = {"trt": "TRT / men's clinic", "hormone": "Hormone clinic", "urology": "Urology", "endocrinology": "Endocrinology"}
e = html.escape


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def usd(n):
    return f"${round(n):,}"


def fmt_date(iso):
    d = dt.date.fromisoformat(iso)
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def miles(a, b):
    t = math.pi / 180
    x = math.sin((b[0] - a[0]) * t / 2) ** 2 + math.cos(a[0] * t) * math.cos(b[0] * t) * math.sin((b[1] - a[1]) * t / 2) ** 2
    return 7917.6 * math.asin(math.sqrt(x))


# ---- the same rules the site uses (assets/app.js: servesState, yearOne) ----
def serves(c, st):
    s = c.get("states") or ""
    if re.search(r"not listed", s, re.I):
        return None
    if re.match(r"all 50 states", s, re.I):
        return None if st == "DC" else True
    if re.search(r"all except", s, re.I):
        return st not in re.split(r"except", s, flags=re.I)[1]
    return st in re.split(r",\s*", s)


def year_one(c):
    if c.get("clinicYear1Estimate"):
        return c["clinicYear1Estimate"], False
    total, est = (c.get("monthly") or 0) * 12 + (c.get("intakeFee") or 0), c.get("intakeFee") is None
    if not c.get("medsIncluded"):
        total, est = total + ASSUME["medCost"] * 12, True
    if c.get("labsIncluded") is False:
        total += c.get("labFee") or ASSUME["labCost"] * ASSUME["labsPerYear"]
        est = est or not c.get("labFee")
    if c.get("labsIncluded") is None:
        total, est = total + ASSUME["labCost"] * ASSUME["labsPerYear"], True
    return total, est


# Clinic-provided estimates: prices a clinic gave us in writing that aren't on its own site.
# Shown with a label, never called the lowest, and dropped to "doesn't publish prices" after reconfirmBy.
def is_clinic_est(c):
    return c.get("sourceType") == "clinic-provided"


def est_label(c):
    return "Clinic-provided estimate (" + dt.date.fromisoformat(c["sourceDate"]).strftime("%b %Y") + ")"


def expire_estimates(data, today):
    """Move clinic-provided estimates past their reconfirmBy date into noPricing (same rule as checker and app.js)."""
    keep = []
    for c in data["clinics"]:
        if is_clinic_est(c) and c.get("reconfirmBy") and c["reconfirmBy"] < today:
            data.setdefault("noPricing", []).append({"name": c["name"], "url": c["url"], "checked": c["checked"],
                "note": f"Its {fmt_date(c['sourceDate'])} price estimate wasn't re-confirmed by {fmt_date(c['reconfirmBy'])}"})
        else:
            keep.append(c)
    data["clinics"] = keep
    return data


def dose_note(c):
    r = c.get("doseRange")
    if not r:
        return ""
    return (f'<span class="dose-note">{r["low"]["mgPerWeek"]}–{r["high"]["mgPerWeek"]} mg/week: '
            f'{usd(r["low"]["year1"])}–{usd(r["high"]["year1"])} first year (shown at {r["modeledMgPerWeek"]} mg)</span>')


def first_published(rows):
    """The cheapest row whose price is on the clinic's own site: the only kind that can be called lowest."""
    return next((r for r in rows if not is_clinic_est(r[2])), None)


def is_trt(c):
    return not (len(c["forms"]) == 1 and c["forms"][0] == "enclomiphene")


# ---- page shell ----
def year_one_parts(c):
    """Same math as year_one() and app.js yearOne(), with the line items. Returns (total, [(label, amount, assumed)], notes, upfront)."""
    if c.get("clinicYear1Estimate"):
        up = c.get("startCost")
        if up is None and (c.get("intakeFee") or c.get("labFee")):
            up = (c.get("intakeFee") or 0) + (c.get("labFee") or 0)
        return c["clinicYear1Estimate"], [(b, None, False) for b in c.get("year1Breakdown") or ["The clinic's own first-year figure"]], [], up
    parts, notes = [], []
    m = c.get("monthly") or 0
    if m:
        kind = "Monthly price" if c.get("model") == "Flat monthly" else "Membership"
        parts.append((f"{kind}: 12 × {usd(m)}", m * 12, False))
    if c.get("intakeFee"):
        parts.append(("Intake or startup fee", c["intakeFee"], False))
    if c.get("intakeFee") is None:
        notes.append("The clinic doesn't publish an intake fee, so none is counted.")
    if not c.get("medsIncluded"):
        parts.append((f"Medication: 12 × ${ASSUME['medCost']} (our assumption)", ASSUME["medCost"] * 12, True))
    labs_assumed = ASSUME["labCost"] * ASSUME["labsPerYear"]
    if c.get("labsIncluded") is False:
        if c.get("labFee"):
            parts.append(("Labs (the clinic's published price)", c["labFee"], False))
        else:
            parts.append((f"Labs: {ASSUME['labsPerYear']} × ${ASSUME['labCost']} (our assumption)", labs_assumed, True))
    if c.get("labsIncluded") is None:
        parts.append((f"Labs: {ASSUME['labsPerYear']} × ${ASSUME['labCost']} (our assumption; the clinic doesn't say if labs are included)", labs_assumed, True))
    if c.get("prepaid"):
        up = c["prepaid"] + (c.get("intakeFee") or 0)
    else:
        up = (c.get("intakeFee") or 0) + m + ((c.get("labFee") or ASSUME["labCost"]) if c.get("labsIncluded") is False else 0)
    return sum(a for _, a, _ in parts), parts, notes, up


def usd_exact(n):
    return usd(n) if float(n).is_integer() else f"${n:,.2f}"


def claimed_tag(c):
    """Paid 'Claimed by clinic' badge. Shown only when data.json has a claimed entry; never affects order or labels."""
    return '<span class="tag claimed">Claimed by clinic · paid</span>' if c.get("claimed") else ""


def clinic_page_body(c, data, ranked, pairs=()):
    total, parts, notes, upfront = year_one_parts(c)
    yn = lambda v, y, n, label: y if v is True else n if v is False else f"{label}: not stated"
    est = is_clinic_est(c)
    tags = "".join([
        claimed_tag(c),
        f'<span class="tag warn">{e(est_label(c))}</span>' if est else "",
        f'<span class="tag model">{e(c["model"])}</span>',
        "" if c.get("verified") else '<span class="tag warn">Unverified price</span>'])
    monthly = usd(c["monthly"]) + "/mo" if c.get("monthly") else e(c.get("monthlyLabel") or "Not a monthly plan")
    rows = "".join(f'<tr><th scope="row">{e(label)}</th><td class="num">{usd_exact(amt) if amt is not None else ""}</td></tr>'
                   for label, amt, _ in parts)
    assumed = any(a for _, _, a in parts)
    if est:
        place = ("This is a clinic-provided estimate: the clinic gave us these prices in writing, and they aren't on its own website yet. "
                 "Estimates are listed after every clinic with published prices and are never called the lowest.")
    else:
        place = ("Where a clinic appears in the comparison depends on the visitor's state and on first-year cost, worked out the same way for every clinic. "
                 "No clinic can pay to change it.")
    sources = [c["sourceUrl"]] + list(c.get("additionalSourceUrls") or [])
    src_items = "".join(f'<li><a href="{e(u)}" target="_blank" rel="noopener">{e(re.sub(r"^https?://(www[.])?", "", u).rstrip("/"))}{EXT_ICON}</a></li>' for u in sources)
    src_kind = ("the written prices the clinic sent us on " + fmt_date(c["sourceDate"]) + (f", to be re-confirmed by {fmt_date(c['reconfirmBy'])}" if c.get("reconfirmBy") else "")
                if est else "the clinic's own website")
    mail = "teamtrtledger@gmail.com"
    subj = urllib.parse.quote(f"Listing correction: {c['name']}")
    contact = c.get("claimed", {}).get("contact") if isinstance(c.get("claimed"), dict) else None
    lists = lambda items: "".join(f"<li>{e(h)}</li>" for h in items)
    mine = [(x, y) for x, y in pairs if c["id"] in (x["id"], y["id"])]
    compare_links = (f'<section class="dir-section" aria-labelledby="cmp"><h2 id="cmp">Compare {e(c["name"])} with similar-priced clinics</h2><ul>'
                     + "".join(f'<li><a href="../../compare/{compare_slug(x, y)}/">{e(c["name"])} vs {e((y if x["id"] == c["id"] else x)["name"])}</a></li>' for x, y in mine)
                     + '</ul></section>') if mine else ""
    return f"""    <div class="dir-head">
      <h1>{e(c['name'])}: TRT cost</h1>
      <div class="tags">{tags}</div>
      <p class="lede">About <b>{usd(total)}</b> in the first year. Prices come from {src_kind}, last checked {fmt_date(c['checked'])}.</p>
      {dose_note(c)}
      <div class="dir-cta">
        <a class="btn-sm" href="{e(c['url'])}" target="_blank" rel="noopener nofollow" data-out="{e(c['id'])}">Visit {e(c['name'])}{EXT_ICON}</a>
        <a class="btn-sm" href="../../#clinic-{e(c['id'])}">Compare with other clinics</a>
      </div>
    </div>
    <section class="dir-section" aria-labelledby="cost">
      <h2 id="cost">First-year cost</h2>
      <div class="stats">
        <div class="stat"><b>{usd(total)}</b><span>Est. first year</span></div>
        <div class="stat"><b>{monthly}</b><span>Listed price</span></div>
        <div class="stat"><b>{usd(upfront) if upfront is not None else 'Not published'}</b><span>To start</span></div>
      </div>
      <div class="panel tablewrap">
        <table class="math">
          <caption class="sr">How the first-year estimate for {e(c['name'])} adds up</caption>
          <tbody>{rows}</tbody>
          <tfoot><tr><th scope="row">Estimated first year</th><td class="num">{usd_exact(total)}</td></tr></tfoot>
        </table>
      </div>
      {''.join(f'<p class="note">{e(n)}</p>' for n in notes)}
      {f'<p class="note">Lines marked “our assumption” use the same default for every clinic that does not publish that cost: ${ASSUME["medCost"]}/month for medication and ${ASSUME["labCost"]} lab panels {ASSUME["labsPerYear"]} times a year. You can change these numbers on the <a href="../../#find">comparison page</a>.</p>' if assumed else ''}
      <p class="note">{place}</p>
    </section>
    <section class="dir-section" aria-labelledby="terms">
      <h2 id="terms">Plan and contract</h2>
      <p class="sub">{e(c['commitment'])}</p>
      <ul>
        <li>{yn(c.get('labsIncluded'), 'Labs included', 'Labs paid separately (counted in the total)', 'Labs')}</li>
        <li>{yn(c.get('medsIncluded'), 'Medication included', 'Medication paid separately (counted in the total)', 'Medication')}</li>
        <li>{yn(c.get('aiIncluded'), 'Estrogen blocker included', 'No estrogen blocker', 'Estrogen blocker')}</li>
        <li>Medication types: {e(', '.join(c['forms'])) if c.get('forms') else 'not listed'}</li>
        <li>hCG: {e(c.get('hcg') or 'Not listed')}</li>
        <li>States served: {e(c.get('states') or 'Not listed')}</li>
      </ul>
    </section>
    {f'<section class="dir-section" aria-labelledby="get"><h2 id="get">What the clinic says you get</h2><ul>{lists(c["highlights"])}</ul></section>' if c.get('highlights') else ''}
    {f'<section class="dir-section" aria-labelledby="watch"><h2 id="watch">Watch out for</h2><ul>{lists(c["watchOuts"])}</ul></section>' if c.get('watchOuts') else ''}
    <section class="dir-section" aria-labelledby="sources">
      <h2 id="sources">Where these prices come from</h2>
      <ul>{src_items}</ul>
      <p class="note">Last checked {fmt_date(c['checked'])}. Most published prices are re-read from the clinic's own website every day, and the rest by hand at least once a week. Prices change, so confirm with the clinic before you pay.</p>
    </section>
    {compare_links}
    <section class="dir-section" aria-labelledby="yours">
      <h2 id="yours">Work at {e(c['name'])}?</h2>
      <p class="sub">If anything here is wrong or out of date, <a href="mailto:{mail}?subject={subj}">email us</a> the page on your website where the correct price is published. We check it and fix the listing.
        Corrections are free and you never need to buy anything to keep your listing accurate. {f'Clinic contact: <a href="{e(contact)}" target="_blank" rel="noopener nofollow">{e(contact)}</a>. ' if contact else ''}<a href="../../for-clinics/">More for clinics</a>.</p>
    </section>"""



def compare_pairs(ranked, k=4):
    """Each ranked clinic against the k clinics nearest to it in first-year cost. Returns sorted unique (a, b) pairs, a.id < b.id."""
    pairs = set()
    for c in ranked:
        cost = year_one(c)[0]
        near = sorted((o for o in ranked if o["id"] != c["id"]), key=lambda o: (abs(year_one(o)[0] - cost), o["id"]))[:k]
        for o in near:
            pairs.add(tuple(sorted((c["id"], o["id"]))))
    by_id = {c["id"]: c for c in ranked}
    return [(by_id[a], by_id[b]) for a, b in sorted(pairs)]


def compare_slug(a, b):
    x, y = sorted((a["id"], b["id"]))
    return f"{x}-vs-{y}"


def compare_page_body(a, b):
    ta, pa, na, ua = year_one_parts(a)
    tb, pb, nb, ub = year_one_parts(b)
    yn = lambda v, y, n: y if v is True else n if v is False else "Not stated"
    monthly = lambda c: usd(c["monthly"]) + "/mo" if c.get("monthly") else e(c.get("monthlyLabel") or "Not a monthly plan")
    src = lambda c: f'<a href="{e(c["sourceUrl"])}" target="_blank" rel="noopener">Source{EXT_ICON}</a>'
    rows = [
        ("Estimated first year", usd(ta), usd(tb)),
        ("Listed price", monthly(a), monthly(b)),
        ("To start", usd(ua) if ua is not None else "Not published", usd(ub) if ub is not None else "Not published"),
        ("Labs", yn(a.get("labsIncluded"), "Included", "Paid separately (counted in the total)"), yn(b.get("labsIncluded"), "Included", "Paid separately (counted in the total)")),
        ("Medication", yn(a.get("medsIncluded"), "Included", "Paid separately (counted in the total)"), yn(b.get("medsIncluded"), "Included", "Paid separately (counted in the total)")),
        ("Estrogen blocker", yn(a.get("aiIncluded"), "Included", "Not included"), yn(b.get("aiIncluded"), "Included", "Not included")),
        ("Medication types", e(", ".join(a.get("forms") or []) or "Not listed"), e(", ".join(b.get("forms") or []) or "Not listed")),
        ("Plan and contract", e(a["commitment"]), e(b["commitment"])),
        ("hCG", e(a.get("hcg") or "Not listed"), e(b.get("hcg") or "Not listed")),
        ("States served", e(a.get("states") or "Not listed"), e(b.get("states") or "Not listed")),
        ("Price last checked", f"{fmt_date(a['checked'])} · {src(a)}", f"{fmt_date(b['checked'])} · {src(b)}"),
    ]
    trs = "".join(f'<tr><th scope="row">{label}</th><td data-label="{e(a["name"])}">{va}</td><td data-label="{e(b["name"])}">{vb}</td></tr>' for label, va, vb in rows)
    if round(ta) == round(tb):
        lead = f"{e(a['name'])} and {e(b['name'])} both come to about <b>{usd(ta)}</b> in the first year."
    else:
        lo, hi, tlo, thi = (a, b, ta, tb) if ta < tb else (b, a, tb, ta)
        lead = (f"{e(lo['name'])} comes to about <b>{usd(tlo)}</b> in the first year and {e(hi['name'])} to about <b>{usd(thi)}</b>, "
                f"a difference of {usd(thi - tlo)}.")
    def math(c, total, parts, notes):
        body = "".join(f'<tr><th scope="row">{e(label)}</th><td class="num">{usd_exact(amt) if amt is not None else ""}</td></tr>' for label, amt, _ in parts)
        return (f'<h3>{e(c["name"])}</h3><div class="panel tablewrap"><table class="math"><tbody>{body}</tbody>'
                f'<tfoot><tr><th scope="row">Estimated first year</th><td class="num">{usd_exact(total)}</td></tr></tfoot></table></div>'
                + "".join(f'<p class="note">{e(n)}</p>' for n in notes)
                + f'<p class="note"><a href="../../online/{e(c["id"])}/">Full listing for {e(c["name"])}</a></p>')
    assumed = any(x for _, _, x in pa + pb)
    return f"""    <div class="dir-head">
      <h1>{e(a['name'])} vs {e(b['name'])}: TRT cost</h1>
      <p class="lede">{lead} Both totals use the same method and the prices each clinic publishes on its own website.</p>
    </div>
    <section class="dir-section" aria-labelledby="side">
      <h2 id="side">Side by side</h2>
      <div class="panel tablewrap">
        <table class="dir-table">
          <thead><tr><th scope="col"></th><th scope="col">{e(a['name'])}</th><th scope="col">{e(b['name'])}</th></tr></thead>
          <tbody>{trs}</tbody>
        </table>
      </div>
      <p class="note">This compares published prices and terms only. It does not compare medical quality, safety or results, and it is not medical advice.
        Whether a clinic can treat you depends on your state: <a href="../../#find">check the clinics for your state</a>.</p>
    </section>
    <section class="dir-section" aria-labelledby="math">
      <h2 id="math">How each first-year total adds up</h2>
      {math(a, ta, pa, na)}
      {math(b, tb, pb, nb)}
      {f'<p class="note">Lines marked “our assumption” use the same default for every clinic that does not publish that cost: ${ASSUME["medCost"]}/month for medication and ${ASSUME["labCost"]} lab panels {ASSUME["labsPerYear"]} times a year. You can change these on the <a href="../../#find">comparison page</a>.</p>' if assumed else ''}
    </section>
    <section class="dir-section" aria-labelledby="more">
      <h2 id="more">More comparisons</h2>
      <p class="sub"><a href="../">All clinic comparisons</a> · <a href="../../online/">All online clinics</a> · <a href="../../#overpaying">Am I overpaying?</a></p>
      <p class="note">No clinic pays to appear here or to be shown first. Clinics are named in alphabetical order.</p>
    </section>"""



THEME_HEAD = ("<script>try{document.documentElement.dataset.theme=localStorage.getItem('trtTheme')||'dark'}catch(e){document.documentElement.dataset.theme='dark'}</script>")
THEME_BTN_JS = ("<script>document.getElementById('themeBtn').addEventListener('click',()=>{const r=document.documentElement;"
                "const dark=r.dataset.theme?r.dataset.theme==='dark':matchMedia('(prefers-color-scheme: dark)').matches;"
                "r.dataset.theme=dark?'light':'dark';try{localStorage.setItem('trtTheme',r.dataset.theme)}catch(e){}});</script>")
GOATCOUNTER = ('<!-- GoatCounter (cookieless): counts page views and clicks on "Visit" links to clinic sites -->'
               '<script data-goatcounter="https://trtledger.goatcounter.com/count" async src="https://gc.zgo.at/count.js"></script>'
               "<script>document.addEventListener('click',e=>{const a=e.target.closest('a[data-out]');"
               "if(a&&window.goatcounter&&window.goatcounter.count)window.goatcounter.count({path:'out/'+a.dataset.out,title:'Visit '+a.dataset.out,event:true})})</script>")
TIP_URL = "https://buy.stripe.com/6oU28qgtxf9n6w48PI7IY02"
TIP_LINE = (f'<p class="note tip-line">TRT Ledger is free and independent. Tips help keep it that way: '
            f'<a href="{TIP_URL}" rel="noopener">Support TRT Ledger</a>.<br>Tips never affect any listing or ranking.</p>')
EXT_ICON = '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6h9v9M18 6 7 17"/></svg>'
LOGO = ('<svg viewBox="0 0 64 64" aria-hidden="true"><rect x="1" y="1" width="62" height="62" rx="18" fill="#13284d" stroke="#9cbcff" stroke-opacity=".3" stroke-width="2"/><rect x="11" y="16" width="11" height="36" rx="4" fill="#9cbcff" fill-opacity=".5"/><rect x="26.5" y="24" width="11" height="28" rx="4" fill="#9cbcff" fill-opacity=".85"/><rect x="42" y="34" width="11" height="18" rx="4" fill="#4fc98f"/><path d="M13 11c10 2 20 9 31 18" stroke="#fff" stroke-width="3.5" fill="none" stroke-linecap="round"/><path d="M45.5 22.5 47 31l-8.6.6" stroke="#fff" stroke-width="3.5" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        '<span>TRT<em>Ledger</em></span>')


def page(path, title, desc, crumbs, body, updated, jsonld):
    if len(title) > 60:
        warnings.warn(f"{path}: title is {len(title)} characters")
    if len(desc) > 155:
        warnings.warn(f"{path}: description is {len(desc)} characters")
    depth = len(Path(path).parts) - 1
    root = "../" * depth
    url = f"{SITE}/{Path(path).parent.as_posix()}/".replace("/./", "/")
    crumb_html = " <span aria-hidden=\"true\">›</span> ".join(
        f'<a href="{root}{href}">{e(name)}</a>' if href is not None else f"<span>{e(name)}</span>" for name, href in crumbs)
    ld = [{"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "name": name,
         "item": (f"{SITE}/{href}".rstrip("/") + "/") if href is not None else url}
        for i, (name, href) in enumerate(crumbs)]}] + jsonld
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(desc)}">
<link rel="canonical" href="{url}">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(desc)}">
<meta property="og:url" content="{url}">
<meta property="og:type" content="website">
{THEME_HEAD}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..900&display=swap" rel="stylesheet">
<link rel="icon" href="{root}assets/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="{root}assets/site.css">
<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="top">
  <div class="wrap topbar">
    <a class="logo" href="{root}" aria-label="TRT Ledger home">{LOGO}</a>
    <nav class="nav" aria-label="Sections">
      <a href="{root}#find" class="nav-cta">Find clinics</a>
      <a href="{root}#overpaying">Am I overpaying?</a>
      <a href="{root}lab-tests/">Lab tests</a>
      <a href="{root}trt/">Browse by state</a>
      <a href="{root}#alerts">Price alerts</a>
    </nav>
    <button type="button" class="icon-btn" id="themeBtn" aria-label="Switch color theme">
      <svg class="sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/><path d="M12 2v2.5M12 19.5V22M2 12h2.5M19.5 12H22M4.9 4.9l1.8 1.8M17.3 17.3l1.8 1.8M4.9 19.1l1.8-1.8M17.3 6.7l1.8-1.8"/></svg>
      <svg class="moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>
    </button>
  </div>
</header>
<main id="main" class="dir-page">
  <div class="wrap">
    <nav class="crumbs" aria-label="Breadcrumb">{crumb_html}</nav>
{body}
  </div>
</main>
<footer class="foot">
  <div class="wrap foot-grid">
    <div>
      <a class="logo" href="{root}">{LOGO}</a>
      <p>An independent price guide. Clinics can't pay to be listed or ranked.</p>
      <p class="note"><a href="{root}#faq">FAQ</a> · <a href="{root}#about">About</a> · <a href="{root}#contact">Contact</a> · <a href="{root}online/">Online clinics</a> · <a href="{root}compare/">Compare clinics</a> · <a href="{root}lab-tests/">Lab test prices</a> · <a href="{root}for-clinics/">For clinics</a></p>
      {TIP_LINE}
    </div>
    <div>
      <h3>How we get our data</h3>
      <ul>
        <li>Most online clinic prices are re-read from the clinic's own website every day; the rest are checked by hand at least once a week. Every listing shows its last check date.</li>
        <li>In-person clinics come from the federal <a href="https://npiregistry.cms.hhs.gov/" target="_blank" rel="noopener">NPI registry</a> and clinic chains' own location lists, refreshed monthly.</li>
      </ul>
      <p class="note">Page updated {fmt_date(updated)}.</p>
    </div>
    <div>
      <h3>Important</h3>
      <p>TRT Ledger is not medical advice and is not a pharmacy or clinic. Prices change; confirm with the provider before you pay. Testosterone is a prescription medication — talk to a licensed clinician.</p>
    </div>
  </div>
</footer>
{THEME_BTN_JS}
{GOATCOUNTER}
<!-- Cloudflare Web Analytics (cookieless) --><script defer src="https://static.cloudflareinsights.com/beacon.min.js" data-cf-beacon='{{"token": "7bbc9c353324479fba8c959db812bccd"}}'></script>
</body>
</html>
"""


def write(path, text):
    p = ROOT / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


# ---- wording helpers ----
def plural(n, one, many=None):
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def mix_sentence(counts):
    """'5 TRT or men's health clinics, 1 hormone clinic and 24 urology practices' (zero counts left out)."""
    parts = [plural(counts[c], *w) for c, w in (
        ("trt", ("TRT or men's health clinic", "TRT or men's health clinics")),
        ("hormone", ("hormone clinic",)),
        ("urology", ("urology practice",)),
        ("endocrinology", ("endocrinology practice",))) if counts[c]]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


# ---- city grouping: one page per real city, whatever the spelling ----
ABBREV = [(r"\bst\.?\s", "saint "), (r"\bste\.?\s", "sainte "), (r"\bft\.?\s", "fort "), (r"\bmt\.?\s", "mount "),
          (r"\bpt\.?\s", "port "), (r"\btwp\b\.?", "township"), (r"\bhts\b\.?", "heights"), (r"\bjct\b\.?", "junction")]
ALIASES = {("NY", "new york city"): "new york", ("NY", "manhattan"): "new york", ("TX", "sugarland"): "sugar land"}


def city_key(city, st):
    k = city.lower().strip()
    k = re.sub(r"[,\s]+(" + st.lower() + r"|d\.?c\.?)$", "", k)        # "Boston, Ma", "Washington Dc"
    for pat, rep in ABBREV:
        k = re.sub(pat, rep, k + " ").strip()
    k = re.sub(r"[^a-z0-9 ]", "", k)
    k = re.sub(r"\s+", " ", k).strip()
    return ALIASES.get((st, k), k)


def edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def median_point(rows):
    lats, lons = sorted(r["lat"] for r in rows), sorted(r["lon"] for r in rows)
    return lats[len(lats) // 2], lons[len(lons) // 2]


def group_cities(rows_by_state):
    cities = {}
    for st, rs in rows_by_state.items():
        groups = defaultdict(list)
        for r in rs:
            if r.get("city"):
                groups[city_key(r["city"], st)].append(r)
        # Fold small misspelled groups ("Astin", "El Pas") into a big same-state city close by
        keys = sorted(groups, key=lambda k: -len(groups[k]))
        for k in keys[::-1]:
            if len(groups.get(k, [])) > 2:
                continue
            for big in keys:
                if big == k or big not in groups or len(groups[big]) < 3:
                    continue
                if (edit_distance(k.replace(" ", ""), big.replace(" ", "")) <= 2 and min(len(k), len(big)) >= 5
                        and miles(median_point(groups[k]), median_point(groups[big])) < 15):
                    groups[big] += groups.pop(k)
                    break
        for k, crs in groups.items():
            if not k:
                continue
            center = median_point(crs)
            # A record whose ZIP puts it far from the rest of its city has a wrong address; keep it off the page
            crs = [r for r in crs if miles(center, (r["lat"], r["lon"])) < 40]
            if not crs:
                continue
            name = Counter(r["city"] for r in crs if not re.search(r"\b(St|Ft|Mt|Pt)\b\.?", r["city"])).most_common(1)
            name = name[0][0] if name else Counter(r["city"] for r in crs).most_common(1)[0][0]
            name = re.sub(r"[,\s]+(" + st + r"|Dc|D\.c\.)$", "", name, flags=re.I)
            counts = Counter(r["cats"][0] for r in crs)
            cities[(st, slug(k))] = {"st": st, "slug": slug(k), "name": name, "rows": crs, "center": median_point(crs),
                                     "counts": counts, "focus": counts["trt"] + counts["hormone"]}
    return cities


# ---- page sections ----
def online_rows(st, data):
    rows = []
    for c in data["clinics"]:
        if not is_trt(c):
            continue
        s = serves(c, st)
        if s is False:
            continue
        cost, est = year_one(c)
        # groups: 0 confirmed for the state, 1 check your state, 2 clinic-provided estimates (always last)
        rows.append((2 if is_clinic_est(c) else 0 if s else 1, cost, c, s, est))
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def compare_link(root, st, anchor="find"):
    return f"{root}?state={st}#{anchor}"


def online_table(st, data, root):
    rows = online_rows(st, data)
    if not rows:
        return ""
    yn = lambda v, y, n: y if v is True else n if v is False else "Not stated"
    trs = []
    n_conf = sum(1 for r in rows if r[0] == 0)
    n_pub = sum(1 for r in rows if r[0] < 2)
    for i, (_, cost, c, s, est) in enumerate(rows):
        if i == n_pub:
            trs.append(f'<tr class="grp"><th colspan="6" scope="rowgroup">Clinic-provided estimates (not yet published on the clinic\'s site) <span class="count">{len(rows) - n_pub}</span><span class="note">Prices the clinic gave us in writing. Listed after published prices and never called the lowest.</span></th></tr>')
        if i == 0 and n_conf:
            trs.append(f'<tr class="grp"><th colspan="6" scope="rowgroup">Confirmed for {e(NAMES[st])} <span class="count">{n_conf}</span></th></tr>')
        if i == n_conf and n_pub > n_conf:
            trs.append(f'<tr class="grp"><th colspan="6" scope="rowgroup">Check your state <span class="count">{n_pub - n_conf}</span><span class="note">These clinics don\'t publish which states they serve.</span></th></tr>')
        tags = "".join([
            "" if s else '<span class="tag warn">Check state</span>',
            "" if c.get("verified") else '<span class="tag warn">Unverified price</span>',
            f'<span class="tag warn">{e(est_label(c))}</span>' if is_clinic_est(c) else "",
            '<span class="tag model">Estimate</span>' if est else ""])
        monthly = usd(c["monthly"]) + "/mo" if c.get("monthly") else e(c.get("monthlyLabel") or "—")
        trs.append(f"""<tr><th scope="row"><a href="{root}online/{e(c['id'])}/">{e(c['name'])}</a> {claimed_tag(c)}{tags}{dose_note(c)}</th>
        <td class="num" data-label="First year">{usd(cost)}</td><td data-label="Price">{monthly}</td><td data-label="Labs">{yn(c.get('labsIncluded'), 'Included', 'Separate (in total)')}</td>
        <td data-label="Medication">{yn(c.get('medsIncluded'), 'Included', 'Separate (in total)')}</td><td data-label="Contract">{e(c['commitment'])}</td></tr>""")
    return f"""
    <section class="dir-section" aria-labelledby="online">
      <h2 id="online">Online TRT clinics that serve {e(NAMES[st])}</h2>
      <p class="sub">{online_lead(st, rows)}</p>
      <div class="panel tablewrap">
        <table class="dir-table">
          <thead><tr><th scope="col">Clinic</th><th scope="col">Est. first year</th><th scope="col">Price</th><th scope="col">Labs</th><th scope="col">Medication</th><th scope="col">Contract</th></tr></thead>
          <tbody>{''.join(trs)}</tbody>
        </table>
      </div>
      <p class="note">First-year estimates include startup fees. Where a clinic doesn't publish a cost we assume ${ASSUME['medCost']}/month for medication and ${ASSUME['labCost']} lab panels {ASSUME['labsPerYear']} times a year ("Estimate").
        Prices checked {fmt_date(data['updated'])}. <a href="{compare_link(root, st)}">Compare them in detail</a> or <a href="{compare_link(root, st, 'overpaying')}">check if you're overpaying</a>.</p>
    </section>"""


def online_lead(st, rows):
    conf = [r for r in rows if r[0] == 0]
    name = NAMES[st]
    if len(conf) == 1:
        lead = f"{e(conf[0][2]['name'])} is the only online clinic that confirms it treats patients in {name}; its first-year cost is about <b>{usd(conf[0][1])}</b>."
    elif conf:
        low = first_published(conf)
        lead = f"{len(conf)} online clinics confirm they treat patients in {name}" + (
            f"; the lowest first-year cost is about <b>{usd(low[1])}</b> at {e(low[2]['name'])}." if low else ".")
    else:
        lead = f"No online clinic we track confirms it treats patients in {name}."
    unsure = sum(1 for r in rows if r[0] == 1)
    n_est = sum(1 for r in rows if r[0] == 2)
    if unsure:
        lead += f" {plural(unsure, 'more clinic', 'more clinics')} don't publish which states they serve." if unsure > 1 else " 1 more clinic doesn't publish which states it serves."
    if n_est:
        lead += (" 1 more has a clinic-provided estimate, listed last." if n_est == 1
                 else f" {n_est} more have clinic-provided estimates, listed last.")
    return lead


def online_summary(st, data, root):
    """City pages: a short pointer to the state's full table instead of repeating it."""
    rows = online_rows(st, data)
    conf = [r for r in rows if r[0] == 0][:3]
    if not rows:
        return ""
    items = "".join(f'<li><b>{e(c["name"])}</b> — about {usd(cost)} in the first year'
                    f'{" — " + e(est_label(c)) if is_clinic_est(c) else " (estimate)" if est else ""}</li>'
                    for _, cost, c, s, est in conf)
    return f"""
    <section class="dir-section" aria-labelledby="online">
      <h2 id="online">Online TRT in {e(NAMES[st])}</h2>
      <p class="sub">{online_lead(st, rows)}</p>
      {f'<ul class="chainlist">{items}</ul>' if items else ''}
      <p class="note"><a href="../#online">See all {plural(len(rows), 'online clinic')} for {e(NAMES[st])}</a> ·
        <a href="{compare_link(root, st)}">compare them in detail</a> · prices checked {fmt_date(data['updated'])}.</p>
    </section>"""


def clinic_li(r, chains):
    where = ", ".join(x for x in [r.get("addr"), r.get("city"), f"{r['st']} {r['zip']}"] if x)
    maps = "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote_plus(f"{r['name']}, {where}")
    phone = r.get("phone")
    tel = f' · <a href="tel:+1{re.sub(r"[^0-9]", "", phone)[-10:]}">{e(phone)}</a>' if phone else ""
    site = f' · <a href="{e(r["url"])}" target="_blank" rel="noopener nofollow">Website</a>' if r.get("url") else ""
    docs = ""
    if r.get("ndocs", 0) > 1:
        docs = f'<div class="row">{r["ndocs"]} providers: {e(", ".join(r["docs"][:3]))}{", …" if r["ndocs"] > 3 else ""}</div>'
    elif r.get("ndocs") == 1 and r["docs"][0] != r["name"]:
        docs = f'<div class="row">{e(r["docs"][0])}</div>'
    chain = chains.get(r.get("chain"))
    price = (f'<div class="row"><b>Pricing:</b> {e(chain["pricing"])}</div>'
             if chain and not chain["pricing"].startswith("Not published") else "")
    tags = " ".join(f'<span class="tag {"trt" if c == "trt" else "model"}">{CAT_SHORT[c]}</span>' for c in r["cats"])
    return (f'<li class="near"><div><b>{e(r["name"])}</b> {tags}</div>'
            f'<div class="row">{e(where)}{tel} · <a href="{e(maps)}" target="_blank" rel="noopener">Map</a>{site}</div>{docs}{price}</li>')


def grouped_clinics(rows, chains):
    out = []
    for cat in CAT_ORDER:
        group = sorted((r for r in rows if r["cats"][0] == cat), key=lambda r: r["name"])
        if group:
            out.append(f'<h3 class="subhead">{CAT_HEAD[cat]} <span class="count">{len(group)}</span></h3>'
                       f'<ol class="nearlist panel">{"".join(clinic_li(r, chains) for r in group)}</ol>')
    return "".join(out)


def faq_block(items):
    body = "".join(f"<details class=\"faq\"><summary>{e(q)}</summary><p>{a}</p></details>" for q, a in items)
    ld = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": html.unescape(re.sub(r"<[^>]+>", "", a))}}
        for q, a in items]}
    return f'<section class="dir-section" aria-labelledby="faq"><h2 id="faq">Common questions</h2>{body}</section>', ld


def cost_answer(st, rows, chains_here):
    conf = [r for r in rows if r[0] == 0]
    low, low_any = first_published(conf), first_published(rows)
    parts = []
    if low:
        parts.append(f"Online clinics that confirm they serve {NAMES[st]} start at about {usd(low[1])} for the first year "
                     f"({e(low[2]['name'])}), including startup fees.")
    elif low_any:
        parts.append(f"Online clinics that may serve {NAMES[st]} (they don't publish their states) start at about "
                     f"{usd(low_any[1])} for the first year ({e(low_any[2]['name'])}), including startup fees.")
    for ch in chains_here:
        if not ch["pricing"].startswith("Not published"):
            parts.append(f"In person, {e(ch['name'])} lists {e(ch['pricing'])}.")
    if not parts:
        parts.append("Most in-person clinics don't publish prices, so call and ask before your first visit.")
    parts.append("Insurance may cover part of the cost when low testosterone is diagnosed; cash-pay clinics usually don't bill insurance.")
    return " ".join(parts)


def online_answer(st, rows):
    conf = [r for r in rows if r[0] == 0]
    conf.sort(key=lambda r: is_clinic_est(r[2]))   # name a clinic whose price is on its own site first
    if len(conf) == 1:
        return f"Yes. {e(conf[0][2]['name'])} confirms it treats patients in {NAMES[st]}."
    if conf:
        return (f"Yes. {e(conf[0][2]['name'])} and {plural(len(conf) - 1, 'other online clinic')} confirm they treat "
                f"patients in {NAMES[st]}.")
    return f"Some online clinics may serve {NAMES[st]} but don't publish their states; confirm with them before you sign up."


LABS_ANSWER = ("Clinics generally require recent blood tests showing low testosterone before they prescribe. "
               "You can order your own lab tests without a doctor visit in most states.")


def city_has_page(c, state_total):
    if c["focus"] >= 1 and len(c["rows"]) >= 2:
        return len(c["rows"]) < 0.9 * state_total or state_total < 20
    return len(c["rows"]) >= 8 and len(c["rows"]) < 0.9 * state_total


def main():
    data = expire_estimates(json.loads((ROOT / "data.json").read_text()), dt.date.today().isoformat())
    chains = {c["id"]: c for c in data.get("inPerson", [])}
    rows = []
    for f in (ROOT / "clinics").glob("[0-9]*.json"):
        rows += json.loads(f.read_text())
    rows = [r for r in rows if r.get("st") in NAMES]
    today = data["updated"]

    by_state = defaultdict(list)
    for r in rows:
        by_state[r["st"]].append(r)
    cities = group_cities(by_state)
    for c in cities.values():
        c["page"] = city_has_page(c, len(by_state[c["st"]]))

    if OUT.exists():
        shutil.rmtree(OUT)
    sitemap = [f"{SITE}/", f"{SITE}/trt/"]
    city_pages = [c for c in cities.values() if c["page"]]

    # ---- city pages ----
    for c in city_pages:
        st, name, crs, counts = c["st"], c["name"], c["rows"], c["counts"]
        path = f"trt/{slug(NAMES[st])}/{c['slug']}/index.html"
        root = "../../../"
        rows_online = online_rows(st, data)
        near = sorted(((miles(c["center"], o["center"]), o) for o in city_pages if o is not c), key=lambda x: x[0])
        near = [(d, o) for d, o in near if d < NEARBY_MILES][:10]
        near_html = ("<section class=\"dir-section\" aria-labelledby=\"nearby\"><h2 id=\"nearby\">Nearby cities</h2><ul class=\"citylist\">"
                     + "".join(f'<li><a href="../../{slug(NAMES[o["st"]])}/{o["slug"]}/">{e(o["name"])}, {o["st"]}</a> '
                               f'<span class="note">{round(d)} mi · {plural(len(o["rows"]), "listing")}</span></li>' for d, o in near)
                     + "</ul></section>") if near else ""
        chains_here = [ch for ch in chains.values() if any(r.get("chain") == ch["id"] for r in crs)]
        summary = f"{plural(len(crs), 'clinic listing')} in {name}: {mix_sentence(counts)}."
        focus = (f" {c['focus']} of them {'focuses' if c['focus'] == 1 else 'focus'} on testosterone or hormones." if c["focus"] else
                 " None are dedicated TRT clinics; some urologists and endocrinologists prescribe testosterone, so call and ask.")
        faq, faq_ld = faq_block([
            (f"How much does TRT cost in {name}?", cost_answer(st, rows_online, chains_here)),
            (f"Where can I get TRT in {name}, {st}?",
             e(summary) + " Urologists and endocrinologists can prescribe testosterone, but not all of them offer TRT — call and ask."),
            (f"Can I get TRT online in {NAMES[st]}?", online_answer(st, rows_online)),
            ("Do I need blood work before starting TRT?", LABS_ANSWER),
        ])
        conf = [r for r in rows_online if r[0] == 0]
        display_name = "Washington" if st == "DC" and name.lower() in ("washington", "washington dc", "washington, dc") else name
        title = f"TRT in {display_name}, {st}: {len(crs)} Clinics & Online Costs"
        if len(title) > 60:
            title = f"TRT in {display_name}, {st}: {len(crs)} Clinic Listings"
        if len(title) > 60:
            title = f"TRT in {display_name}, {st}"
        low = first_published(conf)
        estimate = " (est.)" if low and (low[4] or low[2].get("clinicYear1Estimate")) else ""
        price = f" Online TRT from {usd(low[1])}/first year{estimate}." if low else ""
        desc = f"{len(crs)} clinic listings in {display_name}, {st}.{price} Compare sourced costs, addresses and phone numbers."
        if len(desc) > 155:
            desc = f"{len(crs)} clinic listings in {display_name}, {st}.{price} Compare sourced costs."
        body = f"""
    <header class="dir-head">
      <h1>TRT clinics and doctors in {e(name)}, {st}</h1>
      <p class="lede">{e(summary)}{e(focus)}</p>
      <div class="dir-cta"><a class="cta-btn" href="{compare_link(root, st, 'overpaying')}">Am I overpaying?</a><a class="btn-secondary" href="{compare_link(root, st)}">Compare online clinics</a></div>
    </header>
    <section class="dir-section" aria-labelledby="inperson">
      <h2 id="inperson">In-person clinics in {e(name)}</h2>
      <p class="sub">From the federal NPI registry and clinic chains' own location lists. Not every urologist or endocrinologist offers TRT — call and ask.</p>
      {grouped_clinics(crs, chains)}
    </section>
    {online_summary(st, data, root)}
    {near_html}
    {faq}"""
        write(path, page(path, title, desc, [("TRT Ledger", ""), ("Browse by state", "trt/"),
                                             (NAMES[st], f"trt/{slug(NAMES[st])}/"), (name, None)], body, today, [faq_ld]))
        sitemap.append(f"{SITE}/trt/{slug(NAMES[st])}/{c['slug']}/")

    # ---- state pages ----
    state_total = {}
    for st in sorted(NAMES):
        rs = by_state.get(st, [])
        path = f"trt/{slug(NAMES[st])}/index.html"
        root = "../../"
        counts = Counter(r["cats"][0] for r in rs)
        rows_online = online_rows(st, data)
        st_cities = sorted((c for c in cities.values() if c["st"] == st), key=lambda c: -len(c["rows"]))
        with_page = [c for c in st_cities if c["page"]]
        others = [c for c in st_cities if not c["page"]]
        city_html = ("<ul class=\"citylist cols\">" + "".join(
            f'<li><a href="{c["slug"]}/">{e(c["name"])}</a> <span class="note">{len(c["rows"])}</span></li>' for c in with_page) + "</ul>"
                     if with_page else "")
        if others:
            names_ = sorted(others, key=lambda c: c["name"])
            city_html += (f'<p class="note">{"Also " if with_page else ""}{plural(len(others), "other town")} with fewer listings'
                          f'{" (" + ", ".join(e(c["name"]) for c in names_[:60]) + ("…" if len(names_) > 60 else "") + ")"}. '
                          f'<a href="{compare_link(root, st)}">Search by ZIP code</a> to see them.</p>')
        other_html = ""
        if others:
            other_html = '<section class="dir-section" aria-labelledby="other-towns"><h2 id="other-towns">Clinics in other towns</h2><p class="sub">Listings in towns without a separate city guide. Call to confirm services and availability.</p>'
            for town in sorted(others, key=lambda c: c["name"]):
                other_html += (f'<details class="faq"><summary>{e(town["name"])} — {plural(len(town["rows"]), "listing")}</summary>'
                               + grouped_clinics(town["rows"], chains) + '</details>')
            other_html += '</section>'
        trt_rows = sorted((r for r in rs if r["cats"][0] in ("trt", "hormone")), key=lambda r: (r.get("city", ""), r["name"]))
        trt_html = (f'<ol class="nearlist panel">{"".join(clinic_li(r, chains) for r in trt_rows)}</ol>' if trt_rows
                    else f'<p class="note">No dedicated TRT or hormone clinics are listed in {NAMES[st]} yet. Check online clinic coverage above, '
                         f'and some of the urologists and endocrinologists on the city pages prescribe testosterone — call and ask.</p>')
        chains_here = [ch for ch in chains.values() if ch["locations"].get(st)]
        chain_items = []
        for ch in chains_here:
            listed = sum(1 for r in rs if r.get("chain") == ch["id"])
            n = ch["locations"][st]
            note = "" if listed >= n else f" (from the chain's own list; {plural(listed, 'is', 'are')} in our directory below)" if listed else " (from the chain's own list; not yet in our directory below)"
            chain_items.append(
                f'<li><b>{e(ch["name"])}</b> — {plural(n, "location")} in {NAMES[st]}{note}'
                + (f' · {e(ch["pricing"])}' if not ch["pricing"].startswith("Not published") else "")
                + f' · <a href="{e(ch["locatorUrl"])}" target="_blank" rel="noopener nofollow">Locations</a></li>')
        summary = (f"{plural(len(rs), 'clinic listing')} across {plural(len(st_cities), 'city', 'cities')}: {mix_sentence(counts)}."
                   if rs else f"No in-person clinics are listed in {NAMES[st]} yet.")
        state_total[st] = len(rs)
        faq, faq_ld = faq_block([
            (f"How much does TRT cost in {NAMES[st]}?", cost_answer(st, rows_online, chains_here)),
            (f"Can I get TRT online in {NAMES[st]}?", online_answer(st, rows_online)),
            ("Do I need blood work before starting TRT?", LABS_ANSWER),
        ])
        conf = [r for r in rows_online if r[0] == 0]
        display_state = "Washington, DC" if st == "DC" else NAMES[st]
        title = f"TRT in {display_state}: Online Costs & Clinic Listings"
        low = first_published(conf)
        estimate = " (est.)" if low and (low[4] or low[2].get("clinicYear1Estimate")) else ""
        price = f" Online TRT from {usd(low[1])}/first year{estimate}." if low else ""
        desc = f"{len(rs)} in-person clinic listings in {display_state}.{price} Compare sourced prices and locations."
        body = f"""
    <header class="dir-head">
      <h1>TRT in {e(NAMES[st])}</h1>
      <p class="lede">{e(summary)}</p>
      <div class="dir-cta"><a class="cta-btn" href="{compare_link(root, st)}">Find clinics near my ZIP</a><a class="btn-secondary" href="{compare_link(root, st, 'overpaying')}">Am I overpaying?</a></div>
    </header>
    {online_table(st, data, root)}
    <section class="dir-section" aria-labelledby="cities">
      <h2 id="cities">Clinics by city</h2>
      {city_html or f'<p class="note">No in-person clinics are listed in {NAMES[st]} yet.</p>'}
    </section>
    {'<section class="dir-section" aria-labelledby="chains"><h2 id="chains">Clinic chains in ' + e(NAMES[st]) + '</h2><ul class="chainlist">' + "".join(chain_items) + '</ul></section>' if chain_items else ''}
    <section class="dir-section" aria-labelledby="dedicated">
      <h2 id="dedicated">TRT and hormone clinics in {e(NAMES[st])}</h2>
      {trt_html}
    </section>
    {other_html}
    {faq}"""
        write(path, page(path, title, desc, [("TRT Ledger", ""), ("Browse by state", "trt/"), (NAMES[st], None)],
                         body, today, [faq_ld]))
        sitemap.append(f"{SITE}/trt/{slug(NAMES[st])}/")

    # ---- all-states index ----
    links = "".join(f'<li><a href="{slug(NAMES[st])}/">{e(NAMES[st])}</a> <span class="note">{state_total[st]:,}</span></li>'
                    for st in sorted(NAMES, key=lambda s: NAMES[s]))
    body = f"""
    <header class="dir-head">
      <h1>TRT clinics by state</h1>
      <p class="lede">Online TRT clinics that serve each state, with true first-year costs, and {plural(len(rows), 'in-person TRT, hormone, urology and endocrinology listing')}
        in {plural(len(cities), 'city', 'cities')} across the 50 states and DC, with a guide for {plural(len(city_pages), 'city', 'cities')}.</p>
    </header>
    <section class="dir-section"><ul class="citylist cols">{links}</ul></section>"""
    write("trt/index.html", page("trt/index.html", "TRT Clinics by State: Prices & Locations | TRT Ledger",
                                 "Find TRT clinics in every U.S. state: online clinics with sourced first-year costs and in-person clinics by city.",
                                 [("TRT Ledger", ""), ("Browse by state", None)], body, today, []))

    # ---- one listing page per online clinic (the full first-year math, terms and sources) ----
    online_dir = ROOT / "online"
    if online_dir.exists():
        shutil.rmtree(online_dir)
    ranked = sorted((c for c in data["clinics"] if is_trt(c) and not is_clinic_est(c)), key=lambda c: year_one(c)[0])
    listed = sorted(data["clinics"], key=lambda c: (is_clinic_est(c), year_one(c)[0]))
    pairs = compare_pairs(ranked)
    for c in listed:
        total = year_one(c)[0]
        title = f"{c['name']} TRT Cost: First-Year Price Breakdown"
        if len(title) > 60:
            title = f"{c['name']} TRT Cost | TRT Ledger"
        desc = (f"{c['name']} TRT costs about {usd(total)} in the first year. See the line-by-line math, contract terms, "
                f"what's included and the source for every price.")
        if len(desc) > 155:
            desc = f"{c['name']} TRT costs about {usd(total)} in the first year. See the math, contract terms and the source for every price."
        path = f"online/{c['id']}/index.html"
        write(path, page(path, title, desc, [("TRT Ledger", ""), ("Online clinics", "online/"), (c["name"], None)],
                         clinic_page_body(c, data, ranked, pairs), c["checked"], []))
        sitemap.append(f"{SITE}/online/{c['id']}/")
    trs = "".join(
        f'<tr><th scope="row"><a href="{e(c["id"])}/">{e(c["name"])}</a> {claimed_tag(c)}'
        f'{f"""<span class="tag warn">{e(est_label(c))}</span>""" if is_clinic_est(c) else ""}</th>'
        f'<td class="num" data-label="First year">{usd(year_one(c)[0])}</td>'
        f'<td data-label="Price">{usd(c["monthly"]) + "/mo" if c.get("monthly") else e(c.get("monthlyLabel") or "—")}</td>'
        f'<td data-label="Checked">{fmt_date(c["checked"])}</td></tr>' for c in listed)
    nop = "".join(f'<li><a href="{e(c["url"])}" target="_blank" rel="noopener nofollow">{e(c["name"])}</a> — {e(c["note"])}</li>'
                  for c in data.get("noPricing", []))
    body = f"""    <div class="dir-head">
      <h1>Online TRT clinics</h1>
      <p class="lede">Every online clinic we track, with its own page showing the first-year math line by line, the contract terms and
      the source for each price. To filter by your state and your own costs, <a href="../#find">use the comparison</a>.</p>
    </div>
    <section class="dir-section" aria-labelledby="all">
      <h2 id="all">Clinics with prices</h2>
      <p class="sub">Sorted by estimated first-year cost with the same assumptions for every clinic. Clinic-provided estimates are listed last.</p>
      <div class="panel tablewrap">
        <table class="dir-table">
          <thead><tr><th scope="col">Clinic</th><th scope="col">Est. first year</th><th scope="col">Listed price</th><th scope="col">Checked</th></tr></thead>
          <tbody>{trs}</tbody>
        </table>
      </div>
    </section>
    {f'<section class="dir-section" aria-labelledby="nop"><h2 id="nop">Clinics that do not publish full prices</h2><ul>{nop}</ul></section>' if nop else ''}"""
    write("online/index.html", page("online/index.html", "Online TRT Clinics: Prices and First-Year Costs",
                                    "Every online TRT clinic we track, with a page for each: first-year cost math, contract terms and price sources.",
                                    [("TRT Ledger", ""), ("Online clinics", None)], body, today, []))
    sitemap.append(f"{SITE}/online/")

    # ---- clinic vs clinic comparisons (each clinic against its nearest-priced clinics; neutral, sourced) ----
    compare_dir = ROOT / "compare"
    if compare_dir.exists():
        shutil.rmtree(compare_dir)
    short = lambda c: re.sub(r"\s*\(.*?\)", "", c["name"])
    for a, b in pairs:
        slug_ab = compare_slug(a, b)
        title = f"{short(a)} vs {short(b)}: TRT Cost Compared"
        if len(title) > 60:
            title = f"{short(a)} vs {short(b)} TRT Cost"
        if len(title) > 60:
            title = f"{short(a)} vs {short(b)}"[:60]
        desc = (f"{short(a)} vs {short(b)}: first-year TRT cost, monthly price, labs, medication, contract terms and states, "
                f"side by side with sources.")
        if len(desc) > 155:
            desc = f"{short(a)} vs {short(b)}: first-year TRT cost, price, labs, contract terms and states, side by side."[:155]
        path = f"compare/{slug_ab}/index.html"
        write(path, page(path, title, desc, [("TRT Ledger", ""), ("Compare clinics", "compare/"), (f"{short(a)} vs {short(b)}", None)],
                         compare_page_body(a, b), max(a["checked"], b["checked"]), []))
        sitemap.append(f"{SITE}/compare/{slug_ab}/")
    items = "".join(f'<li><a href="{compare_slug(a, b)}/">{e(a["name"])} vs {e(b["name"])}</a> '
                    f'<span class="note">{usd(year_one(a)[0])} vs {usd(year_one(b)[0])} first year</span></li>' for a, b in pairs)
    body = f"""    <div class="dir-head">
      <h1>Compare TRT clinics</h1>
      <p class="lede">Side-by-side comparisons of online TRT clinics with similar first-year costs: price, labs, medication, contract terms
      and states, each with its source. To compare every clinic for your state at once, <a href="../#find">use the main comparison</a>.</p>
    </div>
    <section class="dir-section" aria-labelledby="pairs">
      <h2 id="pairs">Comparisons</h2>
      <p class="sub">Each clinic is paired with the clinics closest to it in first-year cost. Clinics are named in alphabetical order, and no clinic pays to appear.</p>
      <ul class="citylist cols">{items}</ul>
    </section>"""
    write("compare/index.html", page("compare/index.html", "Compare Online TRT Clinics Side by Side | TRT Ledger",
                                     "Side-by-side TRT clinic comparisons: first-year cost, monthly price, labs, contract terms and states, with sources.",
                                     [("TRT Ledger", ""), ("Compare clinics", None)], body, today, []))
    sitemap.append(f"{SITE}/compare/")

    # ---- for clinics (how clinics work with us; money never buys rank) ----
    mail = "teamtrtledger@gmail.com"
    def mailto(label, subject):
        return f'<a class="btn-sm" href="mailto:{mail}?subject={urllib.parse.quote(subject)}">{label}</a>'
    def offer(title, price, intro, gets, not_gets, terms, subject):
        return (f'<li><h3>{title}</h3><p class="price">{price}</p><p>{intro}</p>'
                f'<h4>What you get</h4><ul>{"".join(f"<li>{g}</li>" for g in gets)}</ul>'
                f'<h4>What it does not include</h4><ul>{"".join(f"<li>{g}</li>" for g in not_gets)}</ul>'
                f'<p class="note">{terms}</p>{mailto("Email us", subject)}</li>')
    n_pub = sum(1 for c in data["clinics"] if not is_clinic_est(c))
    body = f"""    <div class="dir-head">
      <h1>For clinics</h1>
      <p class="lede">TRT Ledger compares what patients really pay in year one. This page explains how your listing works, how to fix it
      for free, and what the paid options do and don't include. Nothing on this page changes where a clinic ranks.</p>
    </div>
    <section class="dir-section" aria-labelledby="listing">
      <h2 id="listing">Your listing</h2>
      <p class="sub">Every online clinic with published prices has its own page with the price we show, the first-year math line by line,
        the contract terms, and a link to the page on your site where we read each price. <a href="../online/">Find your clinic's page</a>.</p>
      <ul>
        <li><strong>Where prices come from.</strong> We read them from your own website, every day for most clinics and at least once a week for the rest, and show the date of the last check.</li>
        <li><strong>How the first-year total is built.</strong> Twelve months of your listed price, plus any intake or startup fee, plus labs and
          medication if they are billed separately. If you don't publish one of those costs we use the same stated assumption for every clinic
          (${ASSUME['medCost']}/month for medication, ${ASSUME['labCost']} lab panels {ASSUME['labsPerYear']} times a year) and mark the total as an estimate.</li>
        <li><strong>Plans with several terms.</strong> When the price depends on the term (for example monthly, 6-month and 12-month prepaid),
          the listing uses the lowest published price, shows what must be paid up front to get it, and lists the other terms.</li>
        <li><strong>Promotions.</strong> We list standing published prices. Short-term promotions and coupon codes aren't used in the math.</li>
      </ul>
    </section>
    <section class="dir-section" aria-labelledby="free">
      <h2 id="free">Free, always: fix or add your listing</h2>
      <p class="sub">You never need to buy anything to correct your listing or keep it accurate. That applies to every clinic, whether or not it pays for anything.</p>
      <ol>
        <li>Email us the address of the page on your website where the correct price or term is published.</li>
        <li>We check the page and update the listing, usually within a week.</li>
        <li>If the price isn't on your website yet, you can send it in writing. We can show it as a labelled “clinic-provided estimate”,
          listed after clinics with published prices, until it is on your site.</li>
      </ol>
      <p class="note">We change facts: prices, fees, terms, what's included, states served. We write the listing ourselves, so clinics can't add marketing copy or remove a fee or a caution.</p>
      {mailto("Send a correction", "Listing correction")}
    </section>
    <section class="dir-section" aria-labelledby="paid">
      <h2 id="paid">Paid options</h2>
      <p class="sub">Three optional services, each with a fixed public price. None of them changes rankings, the cost math or any label.</p>
      <ul class="offer-list">
        {offer("“Claimed by clinic” badge", "$49/month or $399/year",
               "A badge on your listing that reads “Claimed by clinic · paid”. It means your team confirmed your published prices with us and paid for the badge. It is not a review or an endorsement.",
               ["The badge next to your clinic's name", "Your own contact link on your listing page", "A fixed turnaround for price corrections: 5 business days"],
               ["A higher position or a “lowest” label", "Editing the listing's wording", "Analytics, visitor numbers or referral reports", "Any change to how a competitor is shown"],
               "Your prices must be published on your own website. Monthly: cancel any time before the next billing date. Annual: full refund within 14 days. The badge comes off and billing stops if your prices stop being published or are wrong and not fixed within 10 days.",
               "Claimed badge")}
        {offer("Competitor Price Watch", "$29/month",
               "One email a week listing what changed in the published prices of the other clinics we track. Available now.",
               ["Changes to monthly prices, intake or startup fees, lab costs and first-year totals", "Clinics added, and clinics that stopped publishing a price",
                "The source link and check date for every change", f"All {n_pub} clinics with published prices, or a list you choose"],
               ["Private or non-public data: these are the same prices anyone can see on this site", "Any change to your listing or anyone else's"],
               "Renews monthly until you cancel. Cancel any time by replying to any email; billing stops at the end of that month. Ask us for a sample email.",
               "Competitor Price Watch")}
        {offer("TRT market pricing report", "$149 per edition or $449/year (4 quarterly editions)",
               "A PDF report on U.S. TRT pricing built from the published prices on this site and our in-person clinic directory. Available now.",
               ["First-year costs, what plans include and plan models across the clinics we track", "Where totals rely on stated assumptions", "A free 2-page sample on request"],
               ["Medical quality, safety or outcome comparisons", "Investment advice", "Any effect on a clinic's listing or position"],
               "Delivered by email within 1 business day of payment. Licence: internal use by the buying organization. Full refund within 14 days.",
               "Pricing report")}
      </ul>
    </section>
    <section class="dir-section" aria-labelledby="audience">
      <h2 id="audience">Audience and referral data</h2>
      <p class="sub">TRT Ledger launched in November 2026 and is a small, growing site. We don't publish traffic numbers here, but we share current
        visit and page-view figures with any clinic that asks. We don't sell leads, and we don't offer referral or click reports as part of any paid option.</p>
      {mailto("Ask for current numbers", "Audience numbers")}
    </section>
    <section class="dir-section" aria-labelledby="never">
      <h2 id="never">What money never buys</h2>
      <ul>
        <li>A higher ranking or a “best” or “lowest” label.</li>
        <li>Hiding a fee, or removing or burying a competitor.</li>
        <li>Changing how we calculate first-year cost.</li>
      </ul>
      <p class="note">Paid relationships are disclosed next to the clinic they apply to.</p>
    </section>"""
    write("for-clinics/index.html", page(
        "for-clinics/index.html", "For Clinics: Listings, Corrections and Pricing | TRT Ledger",
        "How TRT clinic listings work, how to correct yours for free, and prices for the badge, Price Watch and report. Money never buys rank.",
        [("TRT Ledger", ""), ("For clinics", None)], body, today, []))
    sitemap.append(f"{SITE}/for-clinics/")

    # ---- lab test prices (only the lab rows in data.json, cheapest total first) ----
    usd2 = lambda n: f"${n:,.2f}"
    labs = sorted(data["labs"], key=lambda l: (l["price"] + (l.get("fees") or 0), l["vendor"], l["test"]))
    trs = []
    for l in labs:
        fees = l.get("fees") or 0
        src = e(l["sourceUrl"])
        tag = "" if l.get("verified") else ' <span class="tag warn">Unverified price</span>'
        trs.append(f"""<tr><th scope="row">{e(l['test'])}{tag}</th>
          <td data-label="Seller">{e(l['vendor'])}</td><td data-label="Draw site">{e(l['lab'])}</td>
          <td data-label="Test price"><a href="{src}" target="_blank" rel="noopener">{usd2(l['price'])}</a></td>
          <td data-label="Order fee">{f'<a href="{src}" target="_blank" rel="noopener">{usd2(fees)}</a>' if fees else 'None listed'}</td>
          <td class="num" data-label="Total"><a href="{src}" target="_blank" rel="noopener">{usd2(l['price'] + fees)}</a></td>
          <td data-label="Checked"><span>{fmt_date(l['checked'])} · <a href="{src}" target="_blank" rel="noopener">Source{EXT_ICON}</a></span></td></tr>""")
    n_unver = sum(1 for l in labs if not l.get("verified"))
    unver_note = (f" {'One price is' if n_unver == 1 else ('All ' if n_unver == len(labs) else '') + plural(n_unver, 'price', 'prices') + ' are'} marked “Unverified price”: we read "
                  f"{'it' if n_unver == 1 else 'them'} from a price-listing site, not the seller's own page, so confirm on the seller's site before you pay."
                  if n_unver else "")
    cheapest = labs[0] if labs else None
    lead = (f"The lowest listed total right now is {usd2(cheapest['price'] + (cheapest.get('fees') or 0))} for a "
            f"{e(cheapest['test'].lower())} test from {e(cheapest['vendor'])}." if cheapest else "")
    body = f"""    <div class="dir-head">
      <h1>Testosterone blood test prices</h1>
      <p class="lede">You can order a testosterone blood test online, without a doctor's visit, and get blood drawn at a Quest or Labcorp
      site. Here is what each test costs from sellers that publish their prices, with every fee added in. {lead}</p>
    </div>
    <section class="dir-section" aria-labelledby="prices">
      <h2 id="prices">Prices, cheapest first</h2>
      <p class="sub">Totals are the test price plus any order or physician fee the seller lists. Each price links to where we found it.</p>
      <div class="panel tablewrap">
        <table class="dir-table">
          <thead><tr><th scope="col">Test</th><th scope="col">Seller</th><th scope="col">Draw site</th><th scope="col">Test price</th><th scope="col">Order fee</th><th scope="col">Total</th><th scope="col">Checked</th></tr></thead>
          <tbody>{''.join(trs)}</tbody>
        </table>
      </div>
      <p class="note">Prices exclude any doctor's visit or consultation, and sellers may add tax or change prices at any time.{unver_note}</p>
    </section>
    <section class="dir-section" aria-labelledby="kinds">
      <h2 id="kinds">Total, free and bioavailable testosterone</h2>
      <ul>
        <li><strong>Total testosterone</strong> measures all the testosterone in the sample: the part bound to proteins in the blood and the small part that isn't.</li>
        <li><strong>Free testosterone</strong> measures only the part that isn't bound to proteins.</li>
        <li><strong>Bioavailable (free and weakly bound) testosterone</strong> measures the free part plus the part loosely bound to a protein called albumin.</li>
      </ul>
      <p class="note">These are definitions only. Which test to order and what a result means are questions for a licensed clinician.</p>
    </section>
    <section class="dir-section" aria-labelledby="how">
      <h2 id="how">How ordering works</h2>
      <ol>
        <li>Choose the test on the seller's website and pay online. Some sellers add an order or physician fee; the totals above include it where the seller lists it.</li>
        <li>The seller gives you a lab order, usually by email or in your account.</li>
        <li>Go to the Quest or Labcorp patient service center the seller names. Some take walk-ins; others ask you to book a time.</li>
        <li>The seller posts your results to your account.</li>
      </ol>
      <p class="note">Not every seller can sell tests in every state, and each has its own rules. Check the seller's site before you pay.
        TRT Ledger doesn't sell tests, and no seller pays to be listed here.</p>
    </section>
    <section class="dir-section" aria-labelledby="more">
      <h2 id="more">Comparing TRT clinics?</h2>
      <p class="sub">Some online clinics include lab work in their price and others charge for it. <a href="../#find">Compare online clinics on first-year cost</a>,
        which counts labs, or <a href="../trt/">browse clinics by state</a>.</p>
    </section>"""
    write("lab-tests/index.html", page(
        "lab-tests/index.html", "Cheapest Testosterone Blood Test: No Doctor Visit Needed",
        "Compare prices for total and free testosterone blood tests you can order online and take at Quest or Labcorp. Every fee added, every price sourced.",
        [("TRT Ledger", ""), ("Lab test prices", None)], body, today, []))
    sitemap.append(f"{SITE}/lab-tests/")

    # ---- robots, homepage links ----
    write("robots.txt", f"User-agent: *\nAllow: /\n\nSitemap: {SITE}/sitemap.xml\n")
    index = (ROOT / "index.html").read_text()
    block = ("<!-- states:start -->\n" + "".join(
        f'          <li><a href="trt/{slug(NAMES[st])}/">{e(NAMES[st])}</a></li>\n' for st in sorted(NAMES, key=lambda s: NAMES[s]))
        + "          <!-- states:end -->")
    index = re.sub(r"<!-- states:start -->.*?<!-- states:end -->", lambda m: block, index, flags=re.S)
    (ROOT / "index.html").write_text(index)
    # Content hashes keep unchanged pages from acquiring a fresh sitemap date.
    history_path = ROOT / "pipeline/lastmod.json"
    history = json.loads(history_path.read_text()) if history_path.exists() else {}
    current = {}
    build_date = dt.datetime.now(dt.timezone.utc).date().isoformat()
    for url in sitemap:
        relative = url.removeprefix(SITE).strip("/")
        file = ROOT / relative / "index.html"
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        previous = history.get(url, {})
        modified = previous.get("lastmod", build_date) if previous.get("sha256") == digest else build_date
        current[url] = {"sha256": digest, "lastmod": modified}
    history_path.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
    write("sitemap.xml", '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
          + "".join(f"  <url><loc>{e(u)}</loc><lastmod>{current[u]['lastmod']}</lastmod></url>\n" for u in sitemap) + "</urlset>\n")
    print(f"Wrote {len(city_pages)} city pages, {len(NAMES)} state pages, sitemap with {len(sitemap)} URLs")


if __name__ == "__main__":
    main()
