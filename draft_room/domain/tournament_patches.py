"""LCS 2026 champion eligibility from Riot's versioned Data Dragon rosters."""

# Riot labels the public patches 26.x and the corresponding Data Dragon builds 16.x.
LCS_PATCHES = tuple(f"26.{number}" for number in range(1, 24))

# Data Dragon 16.1.1, using the app's Wukong ID. Later Summoner's Rift releases
# are listed below. Alternate-mode variants are outside this roster.
BASE_ROSTER = frozenset("""
    Aatrox Ahri Akali Akshan Alistar Ambessa Amumu Anivia Annie Aphelios Ashe AurelionSol
    Aurora Azir Bard Belveth Blitzcrank Brand Braum Briar Caitlyn Camille Cassiopeia Chogath
    Corki Darius Diana DrMundo Draven Ekko Elise Evelynn Ezreal Fiddlesticks Fiora Fizz Galio
    Gangplank Garen Gnar Gragas Graves Gwen Hecarim Heimerdinger Hwei Illaoi Irelia Ivern
    Janna JarvanIV Jax Jayce Jhin Jinx KSante Kaisa Kalista Karma Karthus Kassadin Katarina
    Kayle Kayn Kennen Khazix Kindred Kled KogMaw Leblanc LeeSin Leona Lillia Lissandra Lucian
    Lulu Lux Malphite Malzahar Maokai MasterYi Mel Milio MissFortune Mordekaiser Morgana
    Naafiri Nami Nasus Nautilus Neeko Nidalee Nilah Nocturne Nunu Olaf Orianna Ornn Pantheon
    Poppy Pyke Qiyana Quinn Rakan Rammus RekSai Rell Renata Renekton Rengar Riven Rumble Ryze
    Samira Sejuani Senna Seraphine Sett Shaco Shen Shyvana Singed Sion Sivir Skarner Smolder
    Sona Soraka Swain Sylas Syndra TahmKench Taliyah Talon Taric Teemo Thresh Tristana Trundle
    Tryndamere TwistedFate Twitch Udyr Urgot Varus Vayne Veigar Velkoz Vex Vi Viego Viktor
    Vladimir Volibear Warwick Wukong Xayah Xerath XinZhao Yasuo Yone Yorick Yunara Yuumi
    Zaahen Zac Zed Zeri Ziggs Zilean Zoe Zyra
""".split())

RELEASES = {"Locke": 13}
MAJOR_REWORKS = {6: ("Shyvana",)}


def patch_restrictions(patch, champion_ids=None):
    if not patch:
        return {}
    number = int(patch.split(".")[1])
    known = BASE_ROSTER | RELEASES.keys() if champion_ids is None else champion_ids
    available = BASE_ROSTER | {cid for cid, release in RELEASES.items() if number >= release}
    restrictions = {cid: f"Outside the tournament roster · Patch {patch}" for cid in known - available}
    restrictions.update({cid: f"New champion restriction · Patch {patch}"
                         for cid, release in RELEASES.items() if number == release})
    restrictions.update({cid: f"Major rework restriction · Patch {patch}"
                         for cid in MAJOR_REWORKS.get(number, ())})
    return restrictions
