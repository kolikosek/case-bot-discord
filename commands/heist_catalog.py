"""Locations and quick puzzles for the virtual heist game."""
from itertools import permutations


LOCATIONS = {
    "shop": {"name": "Sklep", "emoji": "🏪", "cost": 10_000, "payout": 17_000,
             "cooldown": 30 * 60, "seconds": 72, "description": "Dopasuj znak klucza do skrytki.",
             "games": ("symbol",)},
    "warehouse": {"name": "Magazyn", "emoji": "📦", "cost": 25_000, "payout": 42_000,
                  "cooldown": 45 * 60, "seconds": 68, "description": "Rozpoznaj oznaczenia na skrzyniach.",
                  "games": ("odd", "symbol")},
    "museum": {"name": "Muzeum", "emoji": "🏛️", "cost": 60_000, "payout": 105_000,
               "cooldown": 90 * 60, "seconds": 64, "description": "Zapamiętaj światła w sali wystawowej.",
               "games": ("sequence", "odd", "symbol")},
    "casino": {"name": "Kasyno", "emoji": "🎰", "cost": 125_000, "payout": 225_000,
               "cooldown": 2 * 3600, "seconds": 63, "description": "Odszyfruj liczby i znaki na planszy.",
               "games": ("number", "symbol", "odd", "sequence")},
    "train": {"name": "Pociąg pancerny", "emoji": "🚆", "cost": 220_000, "payout": 400_000,
              "cooldown": 3 * 3600, "seconds": 62, "description": "Przejdź przez pięć zadań w kolejnych wagonach.",
              "games": ("wires", "number", "symbol", "odd", "sequence")},
    "bank": {"name": "Bank", "emoji": "🏦", "cost": 350_000, "payout": 650_000,
             "cooldown": 4 * 3600, "seconds": 61, "description": "Uzupełnij kod i rozwiąż łamigłówki skarbca.",
             "games": ("number", "wires", "order", "odd", "sequence", "symbol")},
    "datacenter": {"name": "Centrum danych", "emoji": "🖥️", "cost": 550_000, "payout": 1_000_000,
                   "cooldown": 6 * 3600, "seconds": 60, "description": "Odczytaj szyfr i przejdź siedem zadań.",
                   "games": ("cipher", "wires", "number", "order", "odd", "sequence", "symbol")},
    "vault": {"name": "Skarbiec królewski", "emoji": "👑", "cost": 800_000, "payout": 1_500_000,
              "cooldown": 8 * 3600, "seconds": 59, "description": "Przejdź trasę i pokonaj wszystkie osiem łamigłówek.",
              "games": ("grid", "cipher", "wires", "number", "order", "odd", "sequence", "symbol")},
}

PUZZLE_NAMES = {
    "symbol": "Ślad klucza", "odd": "Obcy znak", "sequence": "Sekwencja świateł", "number": "Kod liczbowy",
    "wires": "Panel przewodów", "order": "Porządek kart", "cipher": "Szyfr znaków", "grid": "Mapa skarbca",
}
SYMBOLS = ("🟣 Fioletowe koło", "🔷 Niebieski romb", "🟩 Zielony kwadrat", "🔺 Czerwony trójkąt")
WIRE_COLORS = ("czerwony", "niebieski")
WIRE_SHAPES = ("koło", "trójkąt")
GRID_TILES = tuple(f"{row}{column}" for row in "ABC" for column in range(1, 4))
GRID_DIRECTIONS = {(-1, 0): "↑ w górę", (1, 0): "↓ w dół", (0, -1): "← w lewo", (0, 1): "→ w prawo"}


def build_puzzle(kind, rng):
    preview = []
    if kind in {"symbol", "sequence"}:
        options = rng.sample(SYMBOLS, len(SYMBOLS))
        answers = rng.sample(range(len(options)), 1 if kind == "symbol" else 3)
        preview = [options[index] for index in answers]
        prompt = ("Wybierz zapamiętany znak." if kind == "symbol" else
                  "Klikaj zapamiętane znaki w kolejności pokazanej w podglądzie.")
    elif kind == "odd":
        repeated, different = rng.sample(SYMBOLS, 2)
        target = rng.randrange(4)
        options = [f"{index + 1}. {different if index == target else repeated}" for index in range(4)]
        answers = [target]
        prompt = "Trzy pola mają taki sam znak. Wybierz pole z innym znakiem."
    elif kind == "number":
        first = rng.randint(3, 24)
        gap = rng.randint(2, 9)
        correct = first + 3 * gap
        alternatives = [number for number in range(correct - 6, correct + 7) if number != correct]
        options = list(map(str, [correct, *rng.sample(alternatives, 3)]))
        rng.shuffle(options)
        answers = [options.index(str(correct))]
        prompt = f"Uzupełnij ciąg o stałym odstępie. **{first} → {first + gap} → {first + 2 * gap} → ?**"
    elif kind == "wires":
        excluded = rng.choice(WIRE_COLORS)
        shape = rng.choice(WIRE_SHAPES)
        options = [f"{color.capitalize()} · {option_shape}" for color in WIRE_COLORS for option_shape in WIRE_SHAPES]
        rng.shuffle(options)
        color = next(option for option in WIRE_COLORS if option != excluded)
        answers = [options.index(f"{color.capitalize()} · {shape}")]
        prompt = f"Szukany przewód ma oznaczenie **{shape}**. Wyklucz kolor **{excluded}**."
    elif kind == "order":
        cards = rng.sample(range(1, 10), 3)
        options = list(map(str, cards))
        answers = sorted(range(len(cards)), key=cards.__getitem__)
        prompt = "Kliknij trzy karty po kolei, od najmniejszej cyfry do największej."
    elif kind == "cipher":
        signs = rng.sample(("🔑", "🔔", "💎", "🌙"), 3)
        digits = rng.sample("123456789", 3)
        mapping = dict(zip(signs, digits))
        clue = " · ".join(f"{sign} = {value}" for sign, value in mapping.items())
        rng.shuffle(signs)
        correct = "".join(mapping[sign] for sign in signs)
        alternatives = ["".join(values) for values in permutations(digits) if "".join(values) != correct]
        options = [correct, *rng.sample(alternatives, 3)]
        rng.shuffle(options)
        answers = [options.index(correct)]
        prompt = f"Klucz **{clue}**\nWybierz kod dla **{' → '.join(signs)}**."
    elif kind == "grid":
        position = [rng.randrange(3), rng.randrange(3)]
        start = GRID_TILES[3 * position[0] + position[1]]
        path = []
        for axis in rng.sample((0, 1), 2):
            delta = rng.choice([step for step in (-1, 1) if 0 <= position[axis] + step < 3])
            position[axis] += delta
            direction = (delta, 0) if axis == 0 else (0, delta)
            path.append(GRID_DIRECTIONS[direction])
        options = list(GRID_TILES)
        answers = [3 * position[0] + position[1]]
        prompt = (f"Rzędy A–C są od góry, kolumny 1–3 od lewej. Start **{start}**.\n"
                  f"Przejdź **{path[0]}**, potem **{path[1]}**. Na którym polu skończysz?")
    else:
        raise ValueError(f"Nieznana minigra: {kind}")
    return {"kind": kind, "preview": preview, "prompt": prompt, "options": options, "answers": answers}
