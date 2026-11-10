"""Fictional server-coin catalog. These are bot items, not market prices."""
from utils.common import UserError


RARITIES = {
    "consumer": {"name": "Konsumencki", "emoji": "⚪", "color": 0xB0C3D9},
    "industrial": {"name": "Przemysłowy", "emoji": "🔹", "color": 0x5E98D9},
    "milspec": {"name": "Wojskowy", "emoji": "🔵", "color": 0x4B69FF},
    "restricted": {"name": "Zastrzeżony", "emoji": "🟣", "color": 0x8847FF},
    "classified": {"name": "Poufny", "emoji": "🩷", "color": 0xD32CE6},
    "covert": {"name": "Tajny", "emoji": "🔴", "color": 0xEB4B4B},
    "rare": {"name": "Wyjątkowy", "emoji": "🟡", "color": 0xFFD700},
}
WEARS = (
    ("FN", "Prosto z fabryki", 800, 0.00, 0.07, 115),
    ("MW", "Lekkie zużycie", 2000, 0.07, 0.15, 105),
    ("FT", "Po testach bojowych", 4500, 0.15, 0.38, 100),
    ("WW", "Mocne zużycie", 1500, 0.38, 0.45, 85),
    ("BS", "Po ciężkich walkach", 1200, 0.45, 1.00, 70),
)
WEAR_NAMES = {row[0]: row[1] for row in WEARS}
WEIGHTS = (5000, 3000, 1500, 450, 49, 1)
VALUE_RATIOS = (40, 70, 130, 300, 1500, 7500)
SPECS = (
    ("starter", "Pierwszy drop", "📦", 100, "Tani początek kolekcji.", "Miejskie maskowanie", ("P250", "MP9", "FAMAS", "M4A4", "AK-47", "Nóż składany")),
    ("bronze", "Brązowa", "🥉", 200, "Codzienny wybór za monety z pracy.", "Piaskowy szlak", ("Glock-18", "MAC-10", "Galil AR", "USP-S", "M4A1-S", "Nóż myśliwski")),
    ("silver", "Srebrna", "🥈", 400, "Chłodny metal i pierwsze lepsze trafienia.", "Srebrny puls", ("P2000", "UMP-45", "AUG", "Desert Eagle", "AWP", "Bagnet")),
    ("gold", "Złota", "🥇", 750, "Wyższa stawka i mocniejsze nagrody.", "Złoty pył", ("Five-SeveN", "P90", "SG 553", "M4A4", "AK-47", "Karambit")),
    ("neon", "Neonowe miasto", "🌃", 1100, "Fiolet, róż i nocne światła.", "Neonowa fala", ("Tec-9", "MP7", "FAMAS", "USP-S", "M4A1-S", "Nóż motylkowy")),
    ("desert", "Pustynny rajd", "🏜️", 1300, "Kolekcja rozgrzana pustynnym słońcem.", "Pustynne miraże", ("R8 Revolver", "MP5-SD", "AUG", "Desert Eagle", "AK-47", "Nóż szkieletowy")),
    ("arctic", "Arktyczny front", "❄️", 1500, "Lodowe wzory i zimny błysk stali.", "Arktyczny lód", ("P250", "PP-Bizon", "SSG 08", "M4A4", "AWP", "Bagnet M9")),
    ("toxic", "Strefa skażenia", "☢️", 1800, "Zielona kolekcja dla odważnych.", "Toksyczny blask", ("CZ75-Auto", "MP9", "Galil AR", "Glock-18", "M4A1-S", "Nóż talon")),
    ("ocean", "Głębia oceanu", "🌊", 2200, "Granatowe fale i perłowe detale.", "Oceaniczny prąd", ("Dual Berettas", "UMP-45", "SG 553", "USP-S", "AK-47", "Nóż paracord")),
    ("inferno", "Ognista kuźnia", "🔥", 2700, "Czerwone wykończenia i gorące dropy.", "Płomień", ("P2000", "MAC-10", "FAMAS", "Desert Eagle", "M4A4", "Nóż motylkowy")),
    ("cyber", "Cybernetyczna", "🤖", 3300, "Geometryczne wzory nowej generacji.", "Cybernetyczny kod", ("Five-SeveN", "P90", "AUG", "M4A1-S", "AWP", "Karambit")),
    ("royal", "Królewska", "👑", 4000, "Purpura, złoto i prestiż kolekcji.", "Królewska pieczęć", ("Tec-9", "MP7", "SSG 08", "USP-S", "AK-47", "Bagnet M9")),
    ("ak", "Arsenał AK", "⚔️", 4800, "Każdy drop to inny wariant AK-47.", "AK", ("AK-47",) * 6),
    ("m4", "Arsenał M4", "🛡️", 5500, "Kolekcja karabinów M4A4 i M4A1-S.", "M4", ("M4A4", "M4A1-S", "M4A4", "M4A1-S", "M4A4", "M4A1-S")),
    ("awp", "Jedno trafienie", "🎯", 6500, "Sześć autorskich wykończeń AWP.", "AWP", ("AWP",) * 6),
    ("gloves", "Warsztat rękawic", "🧤", 9000, "Rękawice we wszystkich poziomach rzadkości gry.", "Rękawice", ("Rękawice robocze", "Rękawice motocyklowe", "Rękawice specjalisty", "Rękawice sportowe", "Rękawice kierowcy", "Rękawice mistrza")),
    ("blades", "Galeria ostrzy", "🗡️", 12000, "Tylko noże, od prostych po wyjątkowe.", "Ostrza", ("Nóż z hakiem", "Nóż myśliwski", "Nóż składany", "Bagnet M9", "Karambit", "Nóż motylkowy")),
    ("diamond", "Diamentowa korona", "💎", 20000, "Prestiżowa kolekcja z dużą rozpiętością nagród.", "Diamentowy blask", ("Desert Eagle", "USP-S", "M4A1-S", "AK-47", "AWP", "Karambit")),
    ("eco", "Runda ekonomiczna", "🪙", 50, "Mały koszt, początek nowej kolekcji.", "Oszczędny patrol", ("P2000", "MP9", "Nova", "FAMAS", "USP-S", "Nóż z hakiem")),
    ("pistols", "Pistoletowa", "🔫", 300, "Krótkie bronie, wyraziste wykończenia.", "Pierwsza runda", ("Glock-18", "P250", "Five-SeveN", "USP-S", "Desert Eagle", "Dual Berettas")),
    ("smg", "Szybka seria", "⚡", 600, "Mobilność i kolorowe serie.", "Szybki impuls", ("MP9", "MAC-10", "UMP-45", "MP7", "P90", "MP5-SD")),
    ("shotgun", "Bliski kontakt", "💥", 900, "Mocne wzory do walki z bliska.", "Uderzenie", ("Nova", "XM1014", "MAG-7", "Sawed-Off", "Nova", "XM1014")),
    ("sniper", "Punkt obserwacyjny", "🔭", 2200, "Kolekcja dla cierpliwych strzelców.", "Horyzont", ("SSG 08", "G3SG1", "SCAR-20", "AWP", "SSG 08", "AWP")),
    ("emerald", "Szmaragdowy szlak", "💚", 7500, "Zielone refleksy i kamienne detale.", "Szmaragd", ("P250", "MP7", "Galil AR", "M4A1-S", "AWP", "Nóż talon")),
    ("ruby", "Rubinowy żar", "❤️", 10000, "Czerwień rubinu w kolekcjonerskiej odsłonie.", "Rubin", ("Glock-18", "P90", "FAMAS", "Desert Eagle", "AK-47", "Karambit")),
    ("sapphire", "Szafirowa noc", "💙", 15000, "Głęboki błękit i połysk szafiru.", "Szafir", ("USP-S", "MP5-SD", "AUG", "M4A4", "AWP", "Bagnet M9")),
    ("dragon", "Smoczy skarbiec", "🐉", 30000, "Łuski, ogień i legendarne motywy.", "Smocza pieczęć", ("Tec-9", "P90", "SG 553", "M4A1-S", "AK-47", "Nóż motylkowy")),
    ("galaxy", "Galaktyczna", "🌌", 40000, "Gwiezdny pył i kosmiczne gradienty.", "Galaktyka", ("Five-SeveN", "MP9", "SSG 08", "USP-S", "AWP", "Nóż szkieletowy")),
    ("abyss", "Otchłań", "🕳️", 60000, "Ciemna kolekcja z dużą rozpiętością dropów.", "Czarna perła", ("P2000", "UMP-45", "FAMAS", "Desert Eagle", "M4A4", "Nóż paracord")),
    ("legend", "Legenda", "🏆", 100000, "Kolekcja dla największych wirtualnych portfeli.", "Legenda areny", ("Desert Eagle", "USP-S", "M4A1-S", "AK-47", "AWP", "Karambit")),
    ("titan", "Tytanowa", "🦾", 125000, "Szczotkowany tytan i pancerne detale.", "Tytanowy rdzeń", ("P250", "P90", "AUG", "M4A4", "AK-47", "Bagnet M9")),
    ("obsidian", "Obsydianowa", "🖤", 175000, "Wulkaniczne szkło przecięte smugami czerwieni.", "Obsydian", ("Glock-18", "MP7", "SG 553", "USP-S", "AWP", "Nóż talon")),
    ("phoenix", "Odrodzenie Feniksa", "🦅", 250000, "Miedziane pióra i płomienie odrodzenia.", "Skrzydła Feniksa", ("Five-SeveN", "MAC-10", "FAMAS", "Desert Eagle", "AK-47", "Nóż motylkowy")),
    ("celestial", "Niebiańska", "☁️", 350000, "Perłowa biel, błękit i złote konstelacje.", "Niebiańska aura", ("P2000", "MP5-SD", "SSG 08", "M4A1-S", "AWP", "Nóż szkieletowy")),
    ("imperial", "Cesarski skarbiec", "🏯", 500000, "Purpurowy jedwab i cesarskie złocenia.", "Cesarska pieczęć", ("Tec-9", "P90", "Galil AR", "USP-S", "AK-47", "Karambit")),
    ("relic", "Pradawna relikwia", "🏺", 750000, "Starożytne ornamenty w kolekcjonerskiej odsłonie.", "Relikwia", ("Dual Berettas", "MP9", "AUG", "Desert Eagle", "M4A4", "Bagnet M9")),
    ("nova", "Supernowa", "☄️", 1000000, "Eksplozja gwiezdnych barw i rozżarzona stal.", "Serce supernowej", ("Five-SeveN", "UMP-45", "SG 553", "M4A1-S", "AWP", "Nóż motylkowy")),
    ("eternity", "Wieczność", "⌛", 1500000, "Platynowe motywy czasu i nieskończoności.", "Wieczny blask", ("Glock-18", "MP7", "SSG 08", "USP-S", "AK-47", "Nóż szkieletowy")),
    ("sovereign", "Korona władcy", "🔱", 2000000, "Szkarłat, brylantowe detale i królewski przepych.", "Korona władcy", ("Desert Eagle", "P90", "AUG", "M4A4", "AWP", "Karambit")),
    ("singularity", "Osobliwość", "🌀", 3000000, "Najdroższa kolekcja: zakrzywione światło i kosmiczna materia.", "Horyzont zdarzeń", ("USP-S", "MP9", "FAMAS", "M4A1-S", "AK-47", "Nóż motylkowy")),
)
FINISHES = ("Patrol", "Przebłysk", "Impuls", "Widmo", "Dziedzictwo", "Korona")


def _build_catalog():
    result = {}
    rarities = ("industrial", "milspec", "restricted", "classified", "covert", "rare")
    for case_id, name, emoji, price, description, theme, weapons in SPECS:
        drops = []
        for index, (weapon, rarity, weight, ratio) in enumerate(zip(weapons, rarities, WEIGHTS, VALUE_RATIOS)):
            finish = f"{theme} · {FINISHES[index]}"
            drops.append({"name": f"{weapon} | {finish}", "rarity": rarity,
                          "value": max(1, price * ratio // 100), "weight": weight,
                          "stattrak_eligible": case_id not in {"gloves", "blades"} and index != 5})
        result[case_id] = {"id": case_id, "name": name, "emoji": emoji, "price": price,
                           "description": description, "drops": tuple(drops)}
    return result


CASES = _build_catalog()


def get_case(case_id):
    if isinstance(case_id, dict):
        case_id = case_id.get("id")
    try:
        return CASES[case_id]
    except (KeyError, TypeError) as error:
        raise UserError("Nie ma takiej skrzynki. Zobacz dostępne skrzynki w `/skrzynki lista`.") from error


def weighted_choice(rows, rng, weight_key="weight"):
    roll = rng.randrange(sum(row[weight_key] for row in rows))
    for row in rows:
        roll -= row[weight_key]
        if roll < 0:
            return row
    raise RuntimeError("Nieprawidłowa tabela losowania.")


def roll_drop(case_id, rng):
    case = get_case(case_id)
    drop = weighted_choice(case["drops"], rng)
    wear = weighted_choice([{"wear": row, "weight": row[2]} for row in WEARS], rng)["wear"]
    stattrak = bool(drop["stattrak_eligible"] and rng.randrange(10) == 0)
    value = max(1, drop["value"] * wear[5] * (120 if stattrak else 100) // 10000)
    return {"name": drop["name"], "rarity": drop["rarity"], "wear": wear[0], "value": value,
            "stattrak": stattrak, "float_value": round(rng.uniform(wear[3], wear[4]), 8),
            "pattern": rng.randrange(1000)}
