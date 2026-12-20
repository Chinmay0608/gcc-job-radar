import json, os, re, httpx
from dotenv import load_dotenv
load_dotenv()
d = json.load(open("quant_scan.json"))
APAC = re.compile(r"singapore|hong kong|tokyo|japan|sydney|shanghai|beijing|bangalore|india", re.I)
STUDENT = re.compile(r"intern|graduate|new grad", re.I)
SWE = re.compile(r"software|developer|engineer|quant|research|data|machine|ml|ai\b", re.I)
PHD = re.compile(r"phd|postdoc", re.I)
esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;")
def line(n, t, l, u): return f'• <b>{esc(n)}</b> – <a href="{u}">{esc(t.strip())}</a> ({esc(l.strip())})'

india = [line(*x) for x in d["india"]]
apac, swe = [], []
for n, t, l, u in d["global"]:
    if not STUDENT.search(t) or PHD.search(t) or not SWE.search(t): continue
    if APAC.search(l): apac.append(line(n, t, l, u))
    elif re.search(r"software|developer|engineer", t, re.I) and "2027" in t: swe.append(line(n, t, l, u))
msgs = ["🎯 <b>Quant/HFT careers scan</b>\nScanned 159 firms; live boards read for %d (Greenhouse/Lever/Ashby). Others use custom portals – not covered.\n\n🇮🇳 <b>India roles</b> (entry-level)\n%s\n<i>Note: 'Junior Quant Researcher' usually expects MS/PhD or experience.</i>" % (len(d["covered"]), "\n".join(india) or "None found")]
def chunk(title, items):
    cur = title
    for i in items:
        if len(cur) + len(i) > 3800: msgs.append(cur); cur = title + " (cont.)"
        cur += "\n" + i
    msgs.append(cur)
chunk("🌏 <b>APAC internships/grad (Singapore/HK/Tokyo/etc.)</b>", apac)
chunk("💻 <b>Summer 2027 software internships (US/EU, visa permitting)</b>", swe)
tok, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
for m in msgs:
    r = httpx.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": chat, "text": m, "parse_mode": "HTML", "disable_web_page_preview": True})
    print(r.status_code, len(m))
print(len(india), len(apac), len(swe))
