"""Scan quant/HFT firm ATS boards (Greenhouse/Lever/Ashby) for entry-level roles; send to Telegram."""
import asyncio, os, re, sys, json
import httpx
from dotenv import load_dotenv

load_dotenv()
NAMES = """3Red Partners|A Priori Investments|Acadian|Akuna Capital|Albatross Labs|AlphaGrep|AlphaSimplex|Alphataraxia|Alyeska|Ansatz|AQR|Aquatic|Arrowstreet|Aspect Capital|Atto Trading|AXQ|Balyasny|Banyan Alpha|Belvedere Trading|BlackEdge|Bluefin|Blueshift|Boerboel|Brevan Howard|Bridgewater|Cantor|Capital Fund Management|Capstone|Capula|Caxton|Centiva|Chicago Trading Company|Cipher Capital|Citadel|ClearAlpha|CQS|Cubist|Dark Forest|Da Vinci|DE Shaw|Dolat|DRW|Duality|DV Trading|Edgehog|Edgestream|Eisler|Elequin|Emergent Trading|Engineers Gate|Eqvilent|Eschaton|Evergreen|ExodusPoint|Five Rings|Florin Court|Flow Traders|Freestone Grove|G-Research|GAM Systematic|Garda|Gelber|Geneva Trading|Geode|Graham Capital|Graviton|Group One|GSA Capital|GTS|HAP Capital|Headlands|Hudson Bay|Hudson River Trading|IMC|Jacobs Levy|Jain Global|Jane Street|Jocassee|Jump Trading|Kepos|Kore Trading|Laurion|Lord Abbett|Lynx|Mako|Man Group|Mana Partners|Marshall Wace|Maven Securities|Millburn|Monoceros|Nebula|Old Mission|Optiver|Paloma|PanAgora|Parallax|PDT Partners|Peak6|PGIM|Polaris7|Prime Trading|QMS|Qsemble|Quadeye|Quadrature|Quantbot|Quantbox|Quantedge|Quantlab|Quantumrock|Qube|QVR|Radix|Renaissance|Rokos|RSJ|Schonfeld|Segantii|Sensato|Seven Eight|Simplex|Spark|Squarepoint|Stevens|Summit|Sumo|Sunrise|Susquehanna|Systematica|Tanius|Teza|TGS|Tokka|Tower Research|Tradebot|Tradelink|TransMarket|Trexquant|Two Sigma|Valkyrie|Vatic|Vector|Verition|Virtu|Volant|Voleon|Voloridge|Volterra|Walleye|WH Trading|Wincent|Winton|Wintermute|Wolverine|WorldQuant|Xantium|XR Trading|XTX""".split("|")
EXTRA = {"Jane Street": ["janestreet"], "Hudson River Trading": ["hudsonrivertrading", "wehrtyou"], "Two Sigma": ["twosigma"],
         "DE Shaw": ["deshaw"], "Tower Research": ["tower-research-capital", "towerresearchcapital"], "IMC": ["imc", "imc-trading"],
         "Optiver": ["optiver"], "Citadel": ["citadel"], "Jump Trading": ["jumptrading"], "DRW": ["drw"], "Virtu": ["virtu"],
         "G-Research": ["gresearch"], "XTX": ["xtxmarkets"], "Akuna Capital": ["akunacapital"], "Susquehanna": ["sig", "susquehanna"],
         "Squarepoint": ["squarepoint", "squarepointcapital"], "Wintermute": ["wintermute", "wintermute-trading"],
         "Graviton": ["gravitontrading", "graviton"], "Quadeye": ["quadeye"], "AlphaGrep": ["alphagrep"],
         "Five Rings": ["fiverings"], "Flow Traders": ["flowtraders"], "Millennium": ["millennium"], "WorldQuant": ["worldquant"],
         "Voleon": ["voleon"], "Cubist": ["point72"], "Headlands": ["headlandstech", "headlands"], "Old Mission": ["oldmission"],
         "Radix": ["radixtrading"], "Trexquant": ["trexquant"], "Balyasny": ["balyasny", "bamfunds"], "Quantlab": ["quantlab"]}

ENTRY = re.compile(r"\b(intern(ship)?|new\s*grad|graduate|entry|junior|campus|trainee|fresher|early\s*career|apprentice|analyst program|university)\b", re.I)
TECH = re.compile(r"(software|developer|engineer|quant|research|trad|data|ml|machine|systems|infrastructure|sde|swe|core|fpga|low.latency|dev)", re.I)
INDIA = re.compile(r"india|bengaluru|bangalore|mumbai|gurgaon|gurugram|hyderabad|delhi|noida|pune|chennai", re.I)


def slugs(name):
    base = re.sub(r"[^a-z0-9 ]", "", name.lower())
    return list(dict.fromkeys(EXTRA.get(name, []) + [base.replace(" ", ""), base.replace(" ", "-")]))


async def probe(client, name):
    out = []
    for s in slugs(name):
        try:
            r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs")
            if r.status_code == 200:
                for j in r.json().get("jobs", []):
                    out.append((j["title"], j.get("location", {}).get("name", ""), j["absolute_url"]))
            r = await client.get(f"https://api.lever.co/v0/postings/{s}?mode=json")
            if r.status_code == 200 and isinstance(r.json(), list):
                for j in r.json():
                    out.append((j["text"], j.get("categories", {}).get("location", "") or "", j["hostedUrl"]))
            r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{s}")
            if r.status_code == 200:
                for j in r.json().get("jobs", []):
                    out.append((j["title"], j.get("location", ""), j["jobUrl"]))
        except Exception:
            continue
        if out:
            break
    return name, out


async def main():
    sem = asyncio.Semaphore(15)
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
        async def run(n):
            async with sem:
                return await probe(c, n)
        res = await asyncio.gather(*[run(n) for n in NAMES])
    covered = [n for n, o in res if o]
    india, global_int = [], []
    for n, jobs in res:
        for t, loc, u in jobs:
            if not (TECH.search(t) and ENTRY.search(t + " " + ("intern" if "intern" in t.lower() else ""))):
                continue
            (india if INDIA.search(loc) else global_int).append((n, t, loc, u))
    json.dump({"covered": covered, "india": india, "global": global_int}, open("quant_scan.json", "w"), indent=1)
    print(f"covered {len(covered)}/{len(NAMES)}; india {len(india)}; global entry {len(global_int)}")
    return covered, india, global_int


if __name__ == "__main__":
    asyncio.run(main())
