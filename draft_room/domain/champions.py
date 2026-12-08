"""Champion metadata and Riot Data Dragon catalog."""

import json
import re
from urllib.request import urlopen

CDN = "https://ddragon.leagueoflegends.com"
ROLES = ("Top", "Jungle", "Mid", "Bot", "Support")

# Curated starting points for coaching heuristics. Roles are approximate.
ROLE_POOLS = {
    "Top": "Aatrox Ambessa Aurora Camille Chogath Darius DrMundo Fiora Gangplank Gnar Gragas Gwen Illaoi Irelia Jax Jayce Kennen KSante Malphite Mordekaiser Nasus Olaf Ornn Pantheon Poppy Renekton Riven Rumble Sett Shen Singed Sion Smolder TahmKench Teemo Trundle Tryndamere Udyr Urgot Vayne Vladimir Volibear Warwick Wukong Yone Yorick Zac",
    "Jungle": "Amumu Belveth Brand Briar Diana Ekko Elise Evelynn Fiddlesticks Graves Hecarim Ivern JarvanIV Jax Karthus Kayn Khazix Kindred LeeSin Lillia MasterYi Nidalee Nocturne Nunu Olaf Pantheon Poppy Rammus RekSai Rengar Sejuani Shaco Shyvana Skarner Taliyah Trundle Udyr Vi Viego Volibear Warwick Wukong XinZhao Zac",
    "Mid": "Ahri Akali Akshan Anivia Annie AurelionSol Aurora Azir Cassiopeia Corki Diana Ekko Fizz Galio Gragas Hwei Irelia Jayce Kassadin Katarina Kennen Leblanc Lissandra Lux Malzahar Mel Naafiri Neeko Orianna Qiyana Ryze Smolder Swain Sylas Syndra Taliyah Talon Tristana TwistedFate Veigar Velkoz Vex Viktor Vladimir Xerath Yasuo Yone Zed Ziggs Zoe",
    "Bot": "Aphelios Ashe Caitlyn Corki Draven Ezreal Jhin Jinx Kaisa Kalista KogMaw Lucian MissFortune Nilah Samira Senna Sivir Smolder Tristana Twitch Varus Vayne Xayah Zeri Ziggs",
    "Support": "Alistar Ashe Bard Blitzcrank Braum Janna Karma Leona Lulu Lux Maokai Milio Morgana Nami Nautilus Neeko Pantheon Poppy Pyke Rakan Rell Renata Senna Seraphine Sona Soraka Swain TahmKench Taric Thresh Velkoz Xerath Yuumi Zilean Zyra",
}
ROLE_POOLS = {role: set(ids.split()) for role, ids in ROLE_POOLS.items()}
ENGAGE = set("Alistar Amumu Ashe Galio Gnar Gragas JarvanIV Leona Malphite Maokai Nautilus Neeko Nocturne Ornn Rakan Rell Rumble Sejuani Shen Skarner Vi Wukong Zac".split())
FRONTLINE = set("Alistar Amumu Braum Chogath DrMundo Galio Gnar Gragas KSante Leona Malphite Maokai Nautilus Ornn Poppy Rammus Rell Sejuani Shen Sion Skarner TahmKench Zac".split())
MAGIC = set("Ahri Akali Anivia Annie AurelionSol Aurora Azir Brand Cassiopeia Diana Ekko Elise Evelynn Fiddlesticks Fizz Galio Gragas Gwen Hwei Karma Karthus Kassadin Katarina Kennen Leblanc Lillia Lissandra Lux Malzahar Mel Milio Mordekaiser Morgana Neeko Nidalee Orianna Rumble Ryze Seraphine Shyvana Singed Swain Sylas Syndra Taliyah Teemo TwistedFate Veigar Velkoz Vex Viktor Vladimir Xerath Zac Ziggs Zoe Zyra".split())
CARRY = set("Aatrox Akshan Aphelios Ashe Caitlyn Corki Draven Ezreal Fiora Graves Irelia Jayce Jhin Jinx Kalista Kindred Lucian MissFortune Nilah Samira Sivir Smolder Talon Tristana Twitch Varus Vayne Viego Xayah Yasuo Yone Zed Zeri".split())
COMPOSITION_TRAITS = {"Engage": ENGAGE, "Frontline": FRONTLINE, "Magic damage": MAGIC, "Sustained damage": CARRY}
PAIRINGS = {frozenset(pair.split()): reason for pair, reason in {
    "Xayah Rakan": "Xayah and Rakan offer coordinated bot-lane all-in and disengage.",
    "Lucian Nami": "Nami can support Lucian's short burst trades.",
    "Lucian Milio": "Milio can support Lucian's short trades and add range.",
    "Kalista Renata": "Kalista offers engage or extraction to pair with Renata's counter-engage.",
    "Kaisa Nautilus": "Nautilus supplies reliable crowd control for Kai’Sa to follow.",
    "Jinx Lulu": "Lulu brings peel and protection for Jinx's reset fights.",
    "Orianna JarvanIV": "Jarvan can deliver Orianna's ball into a grouped teamfight.",
    "Yasuo Gragas": "Gragas supplies knock-ups for Yasuo to follow.",
}.items()}
NAMES = dict(item.split(":", 1) for item in (
    "AurelionSol:Aurelion Sol|Belveth:Bel'Veth|Chogath:Cho'Gath|DrMundo:Dr. Mundo|"
    "JarvanIV:Jarvan IV|Kaisa:Kai'Sa|Karthus:Karthus|Khazix:Kha'Zix|"
    "KogMaw:Kog'Maw|KSante:K'Sante|Leblanc:LeBlanc|LeeSin:Lee Sin|MasterYi:Master Yi|MissFortune:Miss Fortune|"
    "MonkeyKing:Wukong|Nunu:Nunu & Willump|RekSai:Rek'Sai|Renata:Renata Glasc|TahmKench:Tahm Kench|"
    "TwistedFate:Twisted Fate|Velkoz:Vel'Koz|XinZhao:Xin Zhao|Wukong:Wukong"
).split("|"))


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _roster(entry, version):
    cid = "Wukong" if entry["id"] == "MonkeyKing" else entry["id"]
    return {
        "id": cid,
        "name": entry["name"],
        "roles": [r for r in ROLES if cid in ROLE_POOLS[r]],
        "image": f'{CDN}/cdn/{version}/img/champion/{entry["image"]["full"]}' if version else "",
        "key": entry.get("key", ""),
    }


def fallback_catalog():
    return [_roster({"id": cid, "name": NAMES.get(cid, cid)}, None)
            for cid in sorted(set.union(*ROLE_POOLS.values()))]


class Catalog:
    def __init__(self, cache):
        self.cache = cache
        self.install(fallback_catalog(), None)
        if cache.is_file():
            try:
                cached = json.loads(cache.read_text(encoding="utf-8"))
                self.install(cached["champions"], cached["version"])
            except (ValueError, KeyError, OSError):
                pass

    def install(self, rows, version):
        tagged = ({**row, "composition": [label for label, pool in COMPOSITION_TRAITS.items() if row["id"] in pool]}
                  for row in rows)
        self.rows = sorted(tagged, key=lambda row: row["name"].casefold())
        self.version = version
        self.by_id = {row["id"]: row for row in self.rows}
        self.aliases = {normalize(str(key)): row["id"]
                        for row in self.rows for key in (row["id"], row["name"], row["key"]) if key}
        self.aliases.update({"monkeyking": "Wukong", "mundo": "DrMundo", "renataglasc": "Renata",
                             "nunuandwillump": "Nunu", "jarvan": "JarvanIV"})

    def refresh(self):
        with urlopen(f"{CDN}/api/versions.json", timeout=6) as response:
            version = json.load(response)[0]
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("Invalid Data Dragon version")
        with urlopen(f"{CDN}/cdn/{version}/data/en_US/champion.json", timeout=8) as response:
            result = json.load(response)
        rows = [_roster(entry, version) for entry in result["data"].values()]
        self.install(rows, version)
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        temp = self.cache.with_suffix(".tmp")
        temp.write_text(json.dumps({"champions": rows, "version": version}), encoding="utf-8")
        temp.replace(self.cache)

    def resolve(self, text):
        key = normalize(text)
        return self.aliases.get(key) if key else None

    def name(self, cid):
        return self.by_id.get(cid, {}).get("name", cid or "No ban")
