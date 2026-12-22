"""Curated traits are on a shared 0–100 scale across series.

The tuple keys accept CardCollect's English and romaji series titles. Omitted
traits use the engine's stable fallback. Seasonal finishes use the base name.
"""

LORE = {
    ("marvel rivals",): {
        ("scarlet witch", "wanda maximoff"): dict(Abilities=100, Power=99, Endurance=76),
    },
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


INTRODUCTIONS = {
    "marvel rivals": {
        "scarlet witch": "Wanda wields chaos magic that can distort reality and overwhelm opponents.",
    },
    "one piece": {
        "monkey d luffy": "A pirate captain with a rubbery body who stretches to punch, grab and bounce back from hits.",
        "roronoa zoro": "A pirate swordsman who fights with three blades and can stay on his feet through punishing fights.",
        "nami": "The crew’s navigator. She reads the weather and uses a staff to create gusts and lightning.",
        "sanji": "A ship’s cook who fights with fast, powerful kicks and can set his legs ablaze.",
        "nico robin": "An archaeologist who can sprout extra limbs on nearby surfaces to grab or restrain people.",
        "usopp": "A sharpshooter who uses a slingshot, unusual ammunition and misdirection to outwit stronger opponents.",
        "tony tony chopper": "A reindeer doctor who can transform into different forms for speed, strength or defense.",
        "trafalgar law": "A pirate surgeon who creates a zone where he can move people and objects as if operating on them.",
    },
    "naruto": {
        "naruto uzumaki": "A ninja who makes copies of himself and keeps fighting long after most opponents run out of energy.",
        "sasuke uchiha": "A fast ninja who fights with a sword, lightning techniques and eyes that help him read attacks.",
        "sakura haruno": "A medical ninja who heals injuries and concentrates energy into extremely powerful punches.",
        "kakashi hatake": "A veteran ninja and teacher who studies his opponent’s moves and adapts his tactics mid-fight.",
        "shikamaru nara": "A strategist who predicts opponents’ moves and uses shadows to immobilize them.",
        "itachi uchiha": "A ninja best known for illusions that fool the senses and tactics that draw opponents into traps.",
    },
    "jujutsu kaisen": {
        "satoru gojo": "A sorcerer and teacher who manipulates space, making him extremely hard to touch.",
        "ryoumen sukuna": "A powerful curse who uses invisible slashing attacks and quickly figures out unfamiliar techniques.",
        "yuuji itadori": "A student and close-range fighter with exceptional physical strength and stamina.",
        "megumi fushiguro": "A sorcerer who summons creatures from shadows and uses their different abilities to set traps.",
        "maki zenin": "A weapons specialist who relies on exceptional physical ability and fighting technique.",
    },
    "frieren": {
        "frieren": "A long-lived elf mage with centuries of practice and a vast collection of spells.",
        "fern": "A mage who specializes in casting precise attack and defense spells in quick succession.",
        "stark": "A front-line warrior who swings a heavy axe and can stand his ground against much larger opponents.",
        "himmel": "A swordsman who leads an adventuring party and inspires others through his actions.",
    },
    "death note": {
        "light yagami": "A top student who uses a supernatural notebook and elaborate plans to stay ahead of investigators.",
        "l": "A detective who pieces together tiny clues to track suspects and predict their next move.",
    },
    "haikyuu": {
        "shouyou hinata": "A volleyball player who makes up for his height with quick movement, high jumps and stamina.",
        "tobio kageyama": "A volleyball setter who reads the court and places the ball exactly where a teammate needs it.",
        "daichi sawamura": "A volleyball captain who steadies his team under pressure and leads its defense.",
    },
    "dragon ball": {
        "son gokuu": "A martial artist who adapts quickly in a fight and channels his energy into blasts and transformations.",
        "vegeta": "A highly trained fighter who flies, transforms and concentrates energy into devastating attacks.",
        "son gohan": "A scholar and martial artist with enormous reserves of power when he goes all out.",
        "bulma": "An inventor who solves problems with gadgets, vehicles and engineering.",
    },
    "bleach": {
        "ichigo kurosaki": "A fast swordsman who protects people from spirits and fires waves of energy from his blade.",
        "sousuke aizen": "A master planner who can use his sword to put opponents’ senses under hypnosis.",
        "rukia kuchiki": "A disciplined swordswoman whose blade uses ice and extreme cold.",
    },
    "hunter x hunter": {
        "gon freecss": "An adventurous young Hunter who channels his energy into powerful charged attacks.",
        "killua zoldyck": "A fast, highly trained fighter who channels electricity and uses it to speed up his reactions.",
        "kurapika": "A tactical fighter who conjures chains with different abilities and sets strict rules to strengthen them.",
    },
}
