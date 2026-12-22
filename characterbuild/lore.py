"""Curated traits are on a shared 0–100 scale across series.

The tuple keys accept CardCollect's English and romaji series titles. Omitted
traits use the engine's stable fallback. Seasonal finishes use the base name.
"""

LORE = {
    ("one piece",): {
        ("monkey d luffy", "luffy"): dict(Strength=96, Durability=96, Power=97, Abilities=99, Endurance=99, Leadership=95),
        ("roronoa zoro", "zoro"): dict(Strength=94, Combat=99, Endurance=98, Power=92),
        ("nami",): dict(Intelligence=98, Abilities=86, Leadership=83, Strength=40),
        ("sanji", "vinsmoke sanji"): dict(Speed=96, Combat=97, Power=91, Endurance=90),
        ("nico robin", "robin"): dict(Intelligence=97, Abilities=94, Combat=83),
        ("usopp",): dict(Intelligence=87, Combat=83, Abilities=81, **{"Battle IQ": 90}),
        ("tony tony chopper", "chopper"): dict(Intelligence=94, Abilities=90, Durability=86),
        ("trafalgar law", "trafalgar d water law"): dict(Intelligence=94, Abilities=98, **{"Battle IQ": 95}),
    },
    ("naruto", "naruto shippuden", "naruto shippuuden"): {
        ("naruto uzumaki", "uzumaki naruto", "naruto"): dict(Endurance=99, Power=97, Abilities=95, Leadership=93),
        ("sasuke uchiha", "uchiha sasuke", "sasuke"): dict(Speed=95, Combat=96, Abilities=97, **{"Battle IQ": 94}),
        ("sakura haruno", "haruno sakura", "sakura"): dict(Strength=96, Intelligence=91, Abilities=90, Endurance=91),
        ("kakashi hatake", "hatake kakashi", "kakashi"): dict(Combat=96, Leadership=94, **{"Battle IQ": 98}),
        ("shikamaru nara", "nara shikamaru", "shikamaru"): dict(Intelligence=97, Leadership=93, **{"Battle IQ": 100}),
        ("itachi uchiha", "uchiha itachi", "itachi"): dict(Abilities=99, Intelligence=95, Endurance=52, **{"Battle IQ": 98}),
    },
    ("jujutsu kaisen",): {
        ("satoru gojo", "satoru gojou", "gojo satoru", "gojou satoru", "gojo"): dict(Abilities=100, Durability=97, Speed=96, Power=98),
        ("ryoumen sukuna", "ryomen sukuna", "sukuna"): dict(Power=99, Combat=98, Abilities=98, **{"Battle IQ": 98}),
        ("yuuji itadori", "yuji itadori", "itadori yuuji", "itadori yuji"): dict(Strength=94, Combat=91, Endurance=95),
        ("megumi fushiguro", "fushiguro megumi"): dict(Abilities=92, Intelligence=87, **{"Battle IQ": 92}),
        ("maki zenin", "maki zen in", "zenin maki"): dict(Strength=94, Speed=95, Combat=97),
    },
    ("frieren", "sousou no frieren", "frieren beyond journey s end"): {
        ("frieren",): dict(Abilities=100, Intelligence=98, Power=97, Strength=45, **{"Battle IQ": 96}),
        ("fern",): dict(Abilities=95, Speed=92, Power=89, **{"Battle IQ": 92}),
        ("stark",): dict(Strength=95, Durability=91, Combat=88, Endurance=90),
        ("himmel",): dict(Leadership=99, Combat=95, Speed=91),
    },
    ("death note",): {
        ("light yagami", "yagami light", "light"): dict(Intelligence=99, Abilities=91, Strength=45, **{"Battle IQ": 94}),
        ("l", "l lawliet", "lawliet l"): dict(Intelligence=100, Strength=51, **{"Battle IQ": 95}),
    },
    ("haikyuu", "haikyu", "haikyuu second season"): {
        ("shouyou hinata", "shoyo hinata", "hinata shouyou", "hinata shoyo"): dict(Speed=91, Endurance=94, Power=45),
        ("tobio kageyama", "kageyama tobio"): dict(Intelligence=89, Endurance=89, **{"Battle IQ": 92}),
        ("daichi sawamura", "sawamura daichi"): dict(Leadership=96, Endurance=91),
    },
    ("dragon ball", "dragon ball z", "dragon ball super"): {
        ("son gokuu", "son goku", "gokuu", "goku"): dict(Strength=99, Speed=98, Combat=99, Power=100, Endurance=98, **{"Battle IQ": 94}),
        ("vegeta",): dict(Strength=98, Speed=97, Combat=98, Power=99, Endurance=97),
        ("son gohan", "gohan"): dict(Intelligence=94, Strength=96, Power=98),
        ("bulma", "buruma"): dict(Intelligence=100, Strength=32, Power=30, Combat=30, Leadership=87),
    },
    ("bleach", "bleach sennen kessen hen", "bleach thousand year blood war"): {
        ("ichigo kurosaki", "kurosaki ichigo"): dict(Speed=96, Power=98, Combat=95, Endurance=95),
        ("sousuke aizen", "sosuke aizen", "aizen sousuke"): dict(Intelligence=99, Abilities=99, Power=97, **{"Battle IQ": 98}),
        ("rukia kuchiki", "kuchiki rukia"): dict(Abilities=95, Combat=92, Power=91),
    },
    ("hunter x hunter", "hunter x hunter 2011"): {
        ("gon freecss",): dict(Strength=92, Endurance=96, Power=94),
        ("killua zoldyck",): dict(Speed=97, Combat=95, Abilities=92, **{"Battle IQ": 94}),
        ("kurapika",): dict(Intelligence=95, Abilities=96, **{"Battle IQ": 96}),
    },
}
