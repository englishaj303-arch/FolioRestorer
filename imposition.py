"""Knihařský zlom (imposition) pro FolioRestorer.

Modul přeskládá stránky PDF na tiskové archy tak, aby po vytištění, složení a ořezu
vznikly složky (signatury) ve správném pořadí. Pořadí stran a jejich otočení se
nepočítá z pevných tabulek, ale ze simulace fyzického skládání archu: arch je mřížka
buněk, každý ohyb přehodí polovinu hromádky přes ohyb a výsledná hromádka listů
(shora dolů) udává pořadí listů v knize. Tím vycházejí správně Folio, Quarto, Octavo,
Sextodecimo i malá rozvržení (Petite, Small, Little, Tiny, Mini).

Souřadnice: půdorys i arch mají x doprava a y dolů, řádek 0 je nahoře.
Modul nemá žádnou vazbu na server; vstupy se čistí v sanitizuj_nastaveni().
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

MAX_STRAN_ZDROJE = 10_000
MAX_POLOZEK_VSTUPU = 20_000   # horní mez položek při rozbalování rozsahů
MAX_SLOZEK_VSTUP = 200        # horní mez počtu vlastních délek složek
MAX_ARCHU = 5_000
MAX_VYBRANYCH_ARCHU_NAHLEDU = 12

# --------------------------------------------------------------------------- papír
FORMATY_ARCHU_PT: dict[str, tuple[float, float]] = {
    "A4": (595.0, 842.0), "A5": (420.0, 595.0), "A6": (297.0, 420.0),
    "A7": (210.0, 297.0), "A8": (148.0, 210.0), "A9": (105.0, 148.0),
    "A3": (842.0, 1191.0), "A2": (1191.0, 1684.0),
    "B0": (2834.0, 4008.0), "B1": (2004.0, 2834.0), "B2": (1417.0, 2004.0),
    "B3": (1000.0, 1417.0), "B4": (708.0, 1000.0), "B5": (498.0, 708.0),
    "B6": (354.0, 498.0), "B7": (249.0, 354.0), "B8": (175.0, 249.0),
    "B9": (124.0, 175.0), "B10": (87.0, 124.0),
    "JIS_B0": (2920.0, 4127.0), "JIS_B1": (2064.0, 2920.0), "JIS_B2": (1460.0, 2064.0),
    "JIS_B3": (1032.0, 1460.0), "JIS_B4": (729.0, 1032.0), "JIS_B5": (516.0, 729.0),
    "JIS_B6": (363.0, 516.0), "JIS_B7": (258.0, 363.0),
    "ARCH_E": (2592.0, 3456.0), "ARCH_C": (1296.0, 1728.0), "ARCH_B": (864.0, 1296.0),
    "ARCH_A": (648.0, 864.0), "FLSA": (612.0, 936.0), "FLSE": (648.0, 936.0),
    "HALFLETTER": (396.0, 612.0), "LETTER": (612.0, 792.0), "LEGAL": (612.0, 1008.0),
    "TABLOID": (792.0, 1224.0), "_11X17": (792.0, 1224.0), "LEDGER": (1224.0, 792.0),
    "ID_1": (242.65, 153.0), "ID_2": (297.0, 210.0), "ID_3": (354.0, 249.0),
    "CROWN_QUARTO": (535.0, 697.0), "LARGE_CROWN_QUARTO": (569.0, 731.0),
    "DEMY_QUARTO": (620.0, 782.0), "ROYAL_QUARTO": (671.0, 884.0),
    "CROWN_OCTAVO": (348.0, 527.0), "LARGE_CROWN_OCTAVO": (365.0, 561.0),
    "DEMY_OCTAVO": (391.0, 612.0), "ROYAL_OCTAVO": (442.0, 663.0),
    "SMALL_PAPERBACK": (314.0, 504.0), "PENGUIN_SMALL_PAPERBACK": (314.0, 513.0),
    "PENGUIN_LARGE_PAPERBACK": (365.0, 561.0),
}
MM_NA_PT = 72.0 / 25.4

# --------------------------------------------------------------------------- styly
STYLY_KLASICKE = {"folio": 1, "quarto": 2, "octavo": 3, "sextodecimo": 4}  # počet ohybů
# Malá rozvržení: oblasti (r0, c0, výška, šířka) v buňkách. Každá oblast je jedna
# složka, jejíž folia (2 buňky široká) se složí do harmoniky a nakonec do poloviny.
STYLY_MALE: dict[str, dict] = {
    "petite16": {"radky": 4, "sloupce": 4, "oblasti": [(0, 0, 4, 2), (0, 2, 4, 2)],
                 "nazev": "Petite – 16 buněk na stranu (2 složky po 4 foliích)"},
    "small18": {"radky": 3, "sloupce": 6, "oblasti": [(r, 0, 1, 6) for r in range(3)],
                "nazev": "Small – 18 buněk na stranu (3 složky po 3 foliích)"},
    "little20": {"radky": 5, "sloupce": 4,
                 "oblasti": [(0, 0, 3, 2), (0, 2, 3, 2), (3, 0, 2, 4)],
                 "nazev": "Little – 20 buněk na stranu (složky po 3, 3 a 4 foliích)"},
    "tiny32": {"radky": 4, "sloupce": 8, "oblasti": [(r, 0, 1, 8) for r in range(4)],
               "nazev": "Tiny – 32 buněk na stranu (4 složky po 4 foliích)"},
    "mini60": {"radky": 6, "sloupce": 10,
               "oblasti": [(r, c0, 1, w) for r in range(6) for c0, w in ((0, 4), (4, 6))],
               "nazev": "Mini – 60 buněk na stranu (složky po 2 a 3 foliích)"},
}
STYL_ZINE = "zine8"
VSECHNY_STYLY = (list(STYLY_KLASICKE) + list(STYLY_MALE) + [STYL_ZINE])

NAZVY_STYLU = {
    "folio": "Folio – 2 stránky na stranu archu",
    "quarto": "Quarto – 4 stránky na stranu archu",
    "octavo": "Octavo – 8 stránek na stranu archu",
    "sextodecimo": "Sextodecimo – 16 stránek na stranu archu",
    **{k: v["nazev"] for k, v in STYLY_MALE.items()},
    STYL_ZINE: "Zine na jeden list – 8 stránek, jednostranný tisk, bez řezání",
}


# =========================================================================== simulace
@dataclass
class _Vrstva:
    bunka: tuple[int, int]            # (řádek, sloupec) v archu
    x: int
    y: int
    ex: tuple[int, int] = (1, 0)      # směr „doprava" buňky v půdorysu
    ey: tuple[int, int] = (0, 1)      # směr „dolů" buňky v půdorysu
    otoceno: bool = False             # nahoru směřuje rub


@dataclass(frozen=True)
class Ohyb:
    osa: str                 # "V" svislá ohybová čára, "H" vodorovná
    cara: float | None       # poloha ohybu v půdorysu; None = uprostřed hromádky
    klapka: str              # "left" | "right" | "top" | "bottom"
    nad: bool = True         # klapka se přehodí nahoru (True) nebo pod hromádku


@dataclass
class VysledekSkladani:
    vrstvy: list[_Vrstva]               # hromádka shora dolů
    hrbet: tuple[int, int]              # směr od hromádky k hřbetu v půdorysu
    ohyby: list[dict]                   # popis ohybů pro značky a návod
    radky: int = 0
    sloupce: int = 0


def _simuluj(radky: int, sloupce: int, program: list[Ohyb],
             oblast: tuple[int, int, int, int] | None = None) -> VysledekSkladani:
    """Simuluje postupné skládání (oblasti) archu a vrací hromádku listů shora dolů."""
    r0, c0, vyska, sirka = oblast or (0, 0, radky, sloupce)
    hromadky: dict[tuple[int, int], list[_Vrstva]] = {}
    for r in range(r0, r0 + vyska):
        for c in range(c0, c0 + sirka):
            hromadky[(c, r)] = [_Vrstva((r, c), c, r)]
    popis: list[dict] = []
    hrbet = (1, 0)
    for o in program:
        xs = [p[0] for p in hromadky]
        ys = [p[1] for p in hromadky]
        if o.osa == "V":
            cm = o.cara if o.cara is not None else (min(xs) + max(xs)) / 2.0
            presun = [p for p in hromadky if (p[0] > cm if o.klapka == "right" else p[0] < cm)]
            nova = lambda p, cm=cm: (int(round(2 * cm - p[0])), p[1])  # noqa: E731
            hrbet = (1, 0) if o.klapka == "right" else (-1, 0)   # ohyb je na straně klapky
        else:
            cm = o.cara if o.cara is not None else (min(ys) + max(ys)) / 2.0
            presun = [p for p in hromadky if (p[1] > cm if o.klapka == "bottom" else p[1] < cm)]
            nova = lambda p, cm=cm: (p[0], int(round(2 * cm - p[1])))  # noqa: E731
            hrbet = (0, 1) if o.klapka == "bottom" else (0, -1)
        if not presun:
            raise ValueError("Ohyb nic nepřehazuje.")
        # úseky ohybu v původní mřížce: dvojice sousedních buněk přes ohyb
        usecky = []
        for p in presun:
            q = nova(p)
            for v in hromadky[p]:
                for w in hromadky.get(q, []):
                    if abs(v.bunka[0] - w.bunka[0]) + abs(v.bunka[1] - w.bunka[1]) == 1:
                        usecky.append((v.bunka, w.bunka))
        popis.append({"osa": o.osa, "klapka": o.klapka, "nad": o.nad, "usecky": usecky})
        prenesene: dict[tuple[int, int], list[_Vrstva]] = {}
        for p in presun:
            st = list(reversed(hromadky.pop(p)))
            for v in st:
                if o.osa == "V":
                    v.ex = (-v.ex[0], v.ex[1])
                    v.ey = (-v.ey[0], v.ey[1])
                else:
                    v.ex = (v.ex[0], -v.ex[1])
                    v.ey = (v.ey[0], -v.ey[1])
                v.otoceno = not v.otoceno
                v.x, v.y = nova(p)
            prenesene[nova(p)] = st
        for q, st in prenesene.items():
            cil = hromadky.get(q, [])
            hromadky[q] = (cil + st) if o.nad else (st + cil)
    if len(hromadky) != 1:
        raise ValueError("Program skládání nevede k jediné hromádce.")
    (stos,) = hromadky.values()
    return VysledekSkladani(list(reversed(stos)), hrbet, popis, radky, sloupce)


def _prvni_osa(arch_w: float, arch_h: float) -> str:
    """První ohyb je rovnoběžný s kratší hranou arch (na výšku vodorovný, na šířku svislý)."""
    return "H" if arch_w <= arch_h else "V"


def program_klasicky(pocet_ohybu: int, arch_w: float, arch_h: float,
                     varianta: int = 0) -> tuple[list[Ohyb], int, int]:
    """Půlicí ohyby klasických stylů. Vrací (program, řádků, sloupců).

    Bity varianty volí, která polovina se přehazuje (shora / zdola, zprava / zleva);
    všechny varianty jsou fyzicky správné, liší se jen zrcadlením rozmístění."""
    osa = _prvni_osa(arch_w, arch_h)
    ohyby: list[Ohyb] = []
    radky = sloupce = 1
    for i in range(pocet_ohybu):
        o = osa if i % 2 == 0 else ("V" if osa == "H" else "H")
        bit = (varianta >> i) & 1
        nad = i != 0          # první ohyb dozadu: líc zůstane na vnější straně
        if o == "V":
            sloupce *= 2
            ohyby.append(Ohyb("V", None, "right" if bit == 0 else "left", nad))
        else:
            radky *= 2
            ohyby.append(Ohyb("H", None, "top" if bit == 0 else "bottom", nad))
    return ohyby, radky, sloupce


def program_oblasti(r0: int, c0: int, vyska: int, sirka: int,
                    stred_klapka: str = "left", stred_nad: bool = True,
                    prvni_nad: bool = True) -> list[Ohyb]:
    """Harmonika po foliích (nejdřív vodorovně, pak svisle) a nakonec ohyb středu folia.

    Folio jsou 2 buňky široká, takže poslední ohyb (hřbet) je svislý a půlí folio."""
    program: list[Ohyb] = []
    nad = prvni_nad
    for k in range(sirka // 2 - 1):          # přehazuje se vždy první (levé) folio
        program.append(Ohyb("V", c0 + 2 * k + 1.5, "left", nad))
        nad = not nad
    nad = prvni_nad
    for k in range(vyska - 1):               # a první (horní) řádek folií
        program.append(Ohyb("H", r0 + k + 0.5, "top", nad))
        nad = not nad
    program.append(Ohyb("V", None, stred_klapka, stred_nad))
    return program


# --------------------------------------------------------------------------- otočení stran
def _tecka(a: tuple[int, int], b: tuple[int, int]) -> int:
    return a[0] * b[0] + a[1] * b[1]


def _uhel_obsahu(prava_obsahu_v_ploche: tuple[int, int]) -> int:
    """Úhel (po směru hodin) obsahu v ploše buňky podle směru jeho „doprava"."""
    return {(1, 0): 0, (0, 1): 90, (-1, 0): 180, (0, -1): 270}[prava_obsahu_v_ploche]


def _osy_plochy(v: _Vrstva, plocha: str, preklopeni: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """Směry „doprava" a „dolů" plochy (líc / rub) v půdorysu. Rub se kreslí tak, jak
    vypadá po překlopení archu kolem svislé (`svisla`) či vodorovné (`vodorovna`) osy."""
    ex, ey = v.ex, v.ey
    if plocha == "front":
        return ex, ey
    if preklopeni == "svisla":
        return (-ex[0], -ex[1]), ey
    return ex, (-ey[0], -ey[1])


def uhly_vrstvy(v: _Vrstva, hrbet: tuple[int, int], preklopeni: str) -> dict[str, int]:
    """Úhel otočení stránky pro líc a rub buňky, aby byla po složení vzpřímená a
    hřbet byl vlevo od čtenáře. Vrací {"front": °, "back": °}."""
    vp = (-hrbet[0], -hrbet[1])               # čtenářovo „doprava" (hřbet vlevo)
    uhly: dict[str, int] = {}
    for plocha in ("front", "back"):
        r, d = _osy_plochy(v, plocha, preklopeni)
        nahore = (plocha == "back") == v.otoceno
        if not nahore:                         # spodní plocha se čte po otočení listu
            r, d = (-r[0], r[1]), (-d[0], d[1])
        uhly[plocha] = _uhel_obsahu((_tecka(vp, r), _tecka(vp, d)))
    return uhly


def vrstvy_s_uhly(vys: VysledekSkladani, preklopeni: str) -> list[dict]:
    """Hromádka shora dolů: bunka, líc/rub nahoře a úhly obou ploch."""
    out = []
    for v in vys.vrstvy:
        out.append({
            "bunka": v.bunka,
            "nahore": "back" if v.otoceno else "front",
            "uhel": uhly_vrstvy(v, vys.hrbet, preklopeni),
        })
    return out


# =========================================================================== rozložení
@dataclass
class Oblast:
    r0: int
    c0: int
    vyska: int
    sirka: int
    vrstvy: list[dict]            # hromádka shora dolů (bunka, nahore, uhel)
    hrbet: tuple[int, int]
    ohyby: list[dict]

    @property
    def bunek(self) -> int:
        return self.vyska * self.sirka


@dataclass
class Rozlozeni:
    styl: str
    radky: int
    sloupce: int
    arch_w: float
    arch_h: float
    preklopeni: str
    oblasti: list[Oblast]
    klasicky: bool
    jednostranne: bool = False
    poznamky: list[str] = field(default_factory=list)

    @property
    def sw(self) -> float:
        return self.arch_w / self.sloupce

    @property
    def sh(self) -> float:
        return self.arch_h / self.radky

    @property
    def stran_na_arch(self) -> int:
        """Počet stran knihy, které se vejdou na jeden (oboustranný) arch."""
        if self.jednostranne:
            return sum(o.bunek for o in self.oblasti)
        return sum(2 * o.bunek for o in self.oblasti)


def rozmery_archu_pt(papir: str, jednotka: str, vlastni_w: float, vlastni_h: float,
                     otocit_90: bool) -> tuple[float, float]:
    if papir == "CUSTOM":
        w, h = float(vlastni_w), float(vlastni_h)
        if jednotka == "mm":
            w, h = w * MM_NA_PT, h * MM_NA_PT
    else:
        w, h = FORMATY_ARCHU_PT.get(papir, FORMATY_ARCHU_PT["A4"])
    w, h = max(20.0, w), max(20.0, h)
    return (h, w) if otocit_90 else (w, h)


def _simuluj_s_licem(radky, sloupce, program, oblast=None) -> VysledekSkladani:
    """Simulace, u které je na hromádce nahoře líc (první list = první tištěná strana).
    Je-li nahoře rub, přehodí se způsob prvního ohybu (dozadu x přes vrch)."""
    vys = _simuluj(radky, sloupce, program, oblast)
    if vys.vrstvy[0].otoceno and program:
        o = program[0]
        upraveny = [Ohyb(o.osa, o.cara, o.klapka, not o.nad)] + list(program[1:])
        vys2 = _simuluj(radky, sloupce, upraveny, oblast)
        if not vys2.vrstvy[0].otoceno:
            return vys2
    return vys


def _standardni_podoba(vys: VysledekSkladani, preklopeni: str) -> bool:
    """Vybere variantu, jejíž líc má horní řadu vzhůru nohama a dolní vzpřímenou
    (jako v běžných tabulkách zlomu); u jedné řady vyhoví první."""
    if vys.radky < 2:
        return True
    uhly = vrstvy_s_uhly(vys, preklopeni)
    horni = [u["uhel"]["front"] for u in uhly if u["bunka"][0] == 0]
    dolni = [u["uhel"]["front"] for u in uhly if u["bunka"][0] == vys.radky - 1]
    return all(a == 180 for a in horni) and all(a == 0 for a in dolni)


def vytvor_rozlozeni(styl: str, arch_w: float, arch_h: float,
                     preklopeni: str = "svisla") -> Rozlozeni:
    if styl not in VSECHNY_STYLY:
        styl = "folio"
    poznamky: list[str] = []
    if styl in STYLY_KLASICKE:
        pocet = STYLY_KLASICKE[styl]
        vys = None
        for varianta in range(2 ** pocet):
            prog, radky, sloupce = program_klasicky(pocet, arch_w, arch_h, varianta)
            kand = _simuluj_s_licem(radky, sloupce, prog)
            if vys is None:
                vys = kand
            if not kand.vrstvy[0].otoceno and _standardni_podoba(kand, preklopeni):
                vys = kand
                break
        obl = Oblast(0, 0, radky, sloupce, vrstvy_s_uhly(vys, preklopeni), vys.hrbet, vys.ohyby)
        return Rozlozeni(styl, radky, sloupce, arch_w, arch_h, preklopeni, [obl], True,
                         poznamky=poznamky)
    if styl == STYL_ZINE:
        if arch_w < arch_h:
            arch_w, arch_h = arch_h, arch_w
            poznamky.append("Zine se tiskne na šířku, arch byl otočen.")
        # klasická šablona: horní řada vzhůru nohama 5 4 3 2, dolní řada 6 7 8 1
        stranky = {(0, 0): (5, 180), (0, 1): (4, 180), (0, 2): (3, 180), (0, 3): (2, 180),
                   (1, 0): (6, 0), (1, 1): (7, 0), (1, 2): (8, 0), (1, 3): (1, 0)}
        vrstvy = [None] * 8
        for bunka, (cislo, uhel) in stranky.items():
            vrstvy[cislo - 1] = {"bunka": bunka, "nahore": "front", "uhel": {"front": uhel, "back": 0}}
        obl = Oblast(0, 0, 2, 4, vrstvy, (-1, 0), [])
        return Rozlozeni(styl, 2, 4, arch_w, arch_h, preklopeni, [obl], False,
                         jednostranne=True, poznamky=poznamky)
    cfg = STYLY_MALE[styl]
    if arch_w < arch_h:
        arch_w, arch_h = arch_h, arch_w
        poznamky.append("Toto rozvržení je na šířku, arch byl automaticky otočen.")
    oblasti = []
    for (r0, c0, v, s) in cfg["oblasti"]:
        vys = None
        for klapka, nad, prvni in ((k, n, p) for k in ("left", "right")
                                   for n in (True, False) for p in (True, False)):
            prog = program_oblasti(r0, c0, v, s, klapka, nad, prvni)
            kand = _simuluj(cfg["radky"], cfg["sloupce"], prog, (r0, c0, v, s))
            if vys is None:
                vys = kand
            if not kand.vrstvy[0].otoceno:
                vys = kand
                break
        oblasti.append(Oblast(r0, c0, v, s, vrstvy_s_uhly(vys, preklopeni), vys.hrbet, vys.ohyby))
    return Rozlozeni(styl, cfg["radky"], cfg["sloupce"], arch_w, arch_h, preklopeni, oblasti,
                     False, poznamky=poznamky)


# =========================================================================== vstupy
def rozparsuj_cisla(text: str, maximum: int, *, max_polozek: int = MAX_POLOZEK_VSTUPU,
                    prazdne_je_vse: bool = True) -> tuple[list[int], list[str]]:
    """Bezpečně převede zápis '1-8, 1,3,5-7' na 0-indexované položky 0..maximum-1.

    Chyby ve vstupu se nevyhazují, ale vrací se jako varování. Rozsahy se před
    rozbalením ořežou na platné meze a celkový počet položek je omezený."""
    if maximum <= 0:
        return [], []
    cisty = (text or "").strip()[:2000]
    if not cisty:
        return (list(range(maximum)) if prazdne_je_vse else []), []
    vysledek: list[int] = []
    varovani: list[str] = []
    for surova in re.split(r"[,;]", cisty):
        cast = surova.strip()
        if not cast:
            continue
        m = re.fullmatch(r"(\d{1,9})\s*[-–]\s*(\d{1,9})", cast)
        j = re.fullmatch(r"\d{1,9}", cast)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            krok = 1 if a <= b else -1
            if (a < 1 and b < 1) or (a > maximum and b > maximum):
                varovani.append(f"Rozsah '{cast}' je mimo 1–{maximum}")
                continue
            a, b = max(1, min(maximum, a)), max(1, min(maximum, b))
            cisla = range(a, b + krok, krok)
        elif j:
            n = int(cast)
            if not 1 <= n <= maximum:
                varovani.append(f"Číslo {n} je mimo 1–{maximum}")
                continue
            cisla = range(n, n + 1)
        else:
            varovani.append(f"Neplatný zápis '{cast[:20]}'")
            continue
        for n in cisla:
            if len(vysledek) >= max_polozek:
                varovani.append(f"Příliš mnoho položek, použito prvních {max_polozek}")
                return vysledek, varovani
            vysledek.append(n - 1)
    return vysledek, varovani


def rozparsuj_delky_slozek(text: str) -> tuple[list[int], list[str]]:
    delky: list[int] = []
    varovani: list[str] = []
    for cast in re.split(r"[,;]", (text or "")[:500]):
        cast = cast.strip()
        if not cast:
            continue
        if not re.fullmatch(r"\d{1,3}", cast) or int(cast) < 1:
            varovani.append(f"Neplatná délka složky '{cast[:10]}'")
            continue
        if len(delky) >= MAX_SLOZEK_VSTUP:
            varovani.append("Příliš mnoho délek složek, zbytek se ignoruje")
            break
        delky.append(min(int(cast), 128))
    return delky, varovani


_ENUMY = {
    "zdroj": ("export", "vlastni"),
    "vystup": ("both", "aggregated", "signatures"),
    "zdrojOtaceni": ("none", "rot_cw_90", "rot_ccw_90", "odd_cw_even_ccw", "odd_ccw_even_cw"),
    "typTisku": ("duplex", "single"),
    "preklopeni": ("svisla", "vodorovna"),
    "meritko": ("keep_proportional", "original", "stretch_to_fit"),
    "pozice": ("centered", "snug_against_binding_edge"),
}


def _cislo(v, vychozi: float, lo: float, hi: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return vychozi
    if not math.isfinite(x):
        return vychozi
    return max(lo, min(hi, x))


def _enum(d: dict, klic: str, vychozi: str) -> str:
    v = d.get(klic)
    return v if isinstance(v, str) and v in _ENUMY[klic] else vychozi


def _str(v, max_delka: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", v).strip()[:max_delka] if isinstance(v, str) else ""


def vychozi_nastaveni() -> dict:
    return sanitizuj_nastaveni({})


def sanitizuj_nastaveni(d: dict | None) -> dict:
    """Převede nedůvěryhodný vstup na bezpečné, omezené nastavení zlomu."""
    d = d if isinstance(d, dict) else {}
    okraje = d.get("okraje") if isinstance(d.get("okraje"), dict) else {}
    slozky = d.get("slozky") if isinstance(d.get("slozky"), dict) else {}
    znacky = d.get("znacky") if isinstance(d.get("znacky"), dict) else {}
    sew = znacky.get("sewing") if isinstance(znacky.get("sewing"), dict) else {}
    vl = d.get("vlastniPapir") if isinstance(d.get("vlastniPapir"), dict) else {}
    nah = d.get("nahled") if isinstance(d.get("nahled"), dict) else {}
    papir = d.get("papir") if isinstance(d.get("papir"), str) else "A4"
    if papir != "CUSTOM" and papir not in FORMATY_ARCHU_PT:
        papir = "A4"
    styl = d.get("stylZlomu") if d.get("stylZlomu") in VSECHNY_STYLY else "folio"
    fmt = slozky.get("format")
    return {
        "zdroj": _enum(d, "zdroj", "export"),
        "rozsahStranek": _str(d.get("rozsahStranek"), 500),
        "rezimVystupu": _enum({"vystup": d.get("rezimVystupu")}, "vystup", "both"),
        "zdrojOtaceni": _enum(d, "zdrojOtaceni", "none"),
        "papir": papir,
        "jednotka": "mm" if d.get("jednotka") == "mm" else "pt",
        "vlastniPapir": {"sirka": _cislo(vl.get("sirka"), 595, 1, 20000),
                         "vyska": _cislo(vl.get("vyska"), 842, 1, 20000)},
        "rotaceArchu90": bool(d.get("rotaceArchu90")),
        "typTisku": _enum(d, "typTisku", "duplex"),
        "preklopeni": _enum(d, "preklopeni", "svisla"),
        "stylZlomu": styl,
        "meritkoStranky": _enum({"meritko": d.get("meritkoStranky")}, "meritko", "keep_proportional"),
        "poziceStranky": _enum({"pozice": d.get("poziceStranky")}, "pozice", "centered"),
        "okraje": {k: _cislo(okraje.get(k), 0, -2000, 2000)
                   for k in ("foreEdge", "binding", "top", "bottom")},
        "flyleafs": int(_cislo(d.get("flyleafs"), 1, 0, 64)),
        "prazdnePozice": _str(d.get("prazdnePozice"), 300),
        "creepPt": _cislo(d.get("creepPt"), 0, 0, 50),
        "slozky": {
            "format": fmt if fmt in ("booklet", "perfectbound", "standard", "custom") else "standard",
            "standardniDelka": int(_cislo(slozky.get("standardniDelka"), 4, 1, 128)),
            "vlastniText": _str(slozky.get("vlastniText"), 300),
        },
        "znacky": {
            "foldlines": bool(znacky.get("foldlines")),
            "cutlines": bool(znacky.get("cutlines")),
            "spineBounds": bool(znacky.get("spineBounds")),
            "signatureOrder": bool(znacky.get("signatureOrder")),
            "sewing": {
                "povoleno": bool(sew.get("povoleno")),
                "okrajPt": _cislo(sew.get("okrajPt"), 72, 0, 2000),
                "pocetBodu": int(_cislo(sew.get("pocetBodu"), 3, 1, 30)),
                "sirkaPaskyPt": _cislo(sew.get("sirkaPaskyPt"), 36, 0, 500),
            },
        },
        "nahled": {
            "rezim": "all" if nah.get("rezim") == "all" else "selected",
            "vybraneArchy": _str(nah.get("vybraneArchy"), 200) or "1-2",
        },
    }


# =========================================================================== plán archů
@dataclass
class Polozka:
    bunka: tuple[int, int]        # buňka v pohledu dané strany archu
    stranka: int | None           # index v sekvenci stran (None = prázdná)
    uhel: int
    recto: bool | None            # None = bez hřbetu (zine)
    creep: float = 0.0


@dataclass
class Arch:
    index: int
    podpis: int                   # číslo složky (od 0)
    arch_v_podpisu: int
    archu_v_podpisu: int
    oblast: int
    lic: list[Polozka]
    rub: list[Polozka]


@dataclass
class Plan:
    rozlozeni: Rozlozeni
    sekvence: list[int | None]    # index zdrojové stránky nebo None (prázdná)
    archy: list[Arch]
    slozky: list[int]             # délky složek (archy, u malých rozvržení folia)
    podpisu: int
    varovani: list[str]
    zdroj_stran_zpracovano: int
    celkem_stran: int


def _delky_slozek(n_archu: int, sl: dict, varovani: list[str]) -> list[int]:
    if n_archu <= 0:
        return []
    fmt = sl.get("format", "standard")
    if fmt == "booklet":
        return [n_archu]
    if fmt == "perfectbound":
        return [1] * n_archu
    if fmt == "custom":
        delky, var = rozparsuj_delky_slozek(sl.get("vlastniText", ""))
        varovani.extend(var)
        if delky:
            out, zbyva, i = [], n_archu, 0
            while zbyva > 0:
                d = min(zbyva, delky[i % len(delky)])
                out.append(d)
                zbyva -= d
                i += 1
            return out
        varovani.append("Vlastní délky složek jsou prázdné, použita standardní délka.")
    std = max(1, int(sl.get("standardniDelka", 4)))
    plne, zb = divmod(n_archu, std)
    return [std] * plne + ([zb] if zb else [])


def sestav_sekvenci(pocet_zdroj: int, ns: dict, rozlozeni: Rozlozeni | None = None,
                    ) -> tuple[list[int | None], int, list[str]]:
    """Pořadí stran knihy: vybraný rozsah, vložené prázdné strany, předsádky."""
    varovani: list[str] = []
    vybrane, var = rozparsuj_cisla(ns["rozsahStranek"], pocet_zdroj)
    varovani += var
    if ns["rozsahStranek"].strip() and not vybrane:
        varovani.append("Rozsah stránek nevybral nic, použity všechny stránky.")
        vybrane = list(range(pocet_zdroj))
    zprac = len(vybrane)
    seq: list[int | None] = list(vybrane)
    if ns["prazdnePozice"].strip():
        pozice, var = rozparsuj_cisla(ns["prazdnePozice"], len(seq) + 1, prazdne_je_vse=False,
                                      max_polozek=200)
        varovani += var
        for p in sorted(set(pozice), reverse=True):   # od konce, aby se indexy neposouvaly
            seq.insert(p, None)
    fly = ns["flyleafs"]
    if rozlozeni is not None and rozlozeni.jednostranne:
        fly = 0
    if fly:
        seq = [None] * (2 * fly) + seq + [None] * (2 * fly)
    if len(seq) > 4 * MAX_STRAN_ZDROJE:
        raise ValueError("Příliš mnoho stran.")
    return seq, zprac, varovani


def _polozka(rozlozeni: Rozlozeni, vrstva: dict, plocha: str, stranka: int | None,
             recto: bool | None, creep: float) -> Polozka:
    r, c = vrstva["bunka"]
    if plocha == "back":
        if rozlozeni.preklopeni == "svisla":
            c = rozlozeni.sloupce - 1 - c
        else:
            r = rozlozeni.radky - 1 - r
    return Polozka((r, c), stranka, vrstva["uhel"][plocha], recto, creep)


def _pridej_misto(seq: list[int | None], pocet: int) -> None:
    seq.extend([None] * pocet)


def vytvor_plan(pocet_zdroj: int, ns: dict) -> Plan:
    arch_w, arch_h = rozmery_archu_pt(ns["papir"], ns["jednotka"], ns["vlastniPapir"]["sirka"],
                                      ns["vlastniPapir"]["vyska"], ns["rotaceArchu90"])
    roz = vytvor_rozlozeni(ns["stylZlomu"], arch_w, arch_h, ns["preklopeni"])
    seq, zprac, varovani = sestav_sekvenci(pocet_zdroj, ns, roz)
    if roz.jednostranne and len(seq) > 8:
        varovani.append(f"Zine má jen 8 stran, ostatních {len(seq) - 8} stran se zahodí.")
        seq = seq[:8]
    nastaveno = max(1, roz.stran_na_arch)
    if not seq:
        return Plan(roz, [], [], [], 0, varovani, zprac, 0)
    n_archu = math.ceil(len(seq) / nastaveno)
    if n_archu > MAX_ARCHU:
        raise ValueError("Příliš mnoho archů.")
    _pridej_misto(seq, n_archu * nastaveno - len(seq))
    archy: list[Arch] = []
    if roz.klasicky:
        obl = roz.oblasti[0]
        slozky = _delky_slozek(n_archu, ns["slozky"], varovani)
        listu = len(obl.vrstvy)                   # buněk = listů hromádky jednoho archu
        pul = listu // 2
        zakl = 0
        for g, K in enumerate(slozky):
            for s in range(K):
                lic: list[Polozka] = []
                rub: list[Polozka] = []
                creep = s * ns["creepPt"]
                for p, v in enumerate(obl.vrstvy):
                    i = s * pul + p if p < pul else 2 * K * pul - 1 - (s * pul + (listu - 1 - p))
                    nahore_idx, dole_idx = zakl + 2 * i, zakl + 2 * i + 1
                    na = {v["nahore"]: nahore_idx,
                          ("back" if v["nahore"] == "front" else "front"): dole_idx}
                    # nahoře je recto (lichá strana, hřbet vlevo), dole verso
                    lic.append(_polozka(roz, v, "front", na["front"], v["nahore"] == "front", creep))
                    rub.append(_polozka(roz, v, "back", na["back"], v["nahore"] == "back", creep))
                archy.append(Arch(len(archy), g, s, K, 0, lic, rub))
            zakl += K * roz.stran_na_arch
    else:
        zakl = 0
        podpis = 0
        slozky = []
        for a in range(n_archu):
            lic, rub = [], []
            prvni_podpis = podpis
            for obl in roz.oblasti:
                for i, v in enumerate(obl.vrstvy):
                    if roz.jednostranne:
                        lic.append(_polozka(roz, v, "front", zakl + i, None, 0.0))
                        continue
                    na = {v["nahore"]: zakl + 2 * i,
                          ("back" if v["nahore"] == "front" else "front"): zakl + 2 * i + 1}
                    lic.append(_polozka(roz, v, "front", na["front"], v["nahore"] == "front", 0.0))
                    rub.append(_polozka(roz, v, "back", na["back"], v["nahore"] == "back", 0.0))
                slozky.append(max(1, len(obl.vrstvy) // 2))   # počet folií složky
                zakl += obl.bunek * (1 if roz.jednostranne else 2)
                podpis += 1
            archy.append(Arch(len(archy), prvni_podpis, a, 1, 0, lic, rub))
    return Plan(roz, seq, archy, slozky, len(slozky), varovani, zprac, len(seq))


# =========================================================================== geometrie
def uhel_zdrojove_stranky(rezim: str, cislo_strany_1: int) -> int:
    """Otočení zdrojové stránky před zlomem (Source Manipulation)."""
    if rezim == "rot_cw_90":
        return 90
    if rezim == "rot_ccw_90":
        return 270
    liche = cislo_strany_1 % 2 == 1
    if rezim == "odd_cw_even_ccw":
        return 90 if liche else 270
    if rezim == "odd_ccw_even_cw":
        return 270 if liche else 90
    return 0


def _bunka_na_arch(u: float, v: float, uhel: int, sw: float, sh: float) -> tuple[float, float]:
    """Bod z pohledu vzpřímené stránky do souřadnic buňky (po otočení o `uhel` po směru hodin)."""
    if uhel == 90:
        return sw - v, u
    if uhel == 180:
        return sw - u, sh - v
    if uhel == 270:
        return v, sh - u
    return u, v


def geometrie_stranky(pw: float, ph: float, sw: float, sh: float, uhel: int,
                      recto: bool | None, okraje: dict, meritko: str, pozice: str,
                      creep: float = 0.0) -> dict:
    """Umístění stránky (pw x ph) v buňce sw x sh otočené o `uhel`.

    Vrací obdélník v buňce (x0, y0, x1, y1), měřítka a odsazení ve vzpřímeném pohledu
    (od hřbetu, shora, od přední hrany, zdola), jako ve zdrojové aplikaci."""
    uw, uh = (sw, sh) if uhel in (0, 180) else (sh, sw)
    vazba, predni = okraje["binding"], okraje["foreEdge"]
    if recto is None:
        levy = pravy = (vazba + predni) / 2.0
    elif recto:
        levy, pravy = vazba, predni
    else:
        levy, pravy = predni, vazba
    horni, dolni = okraje["top"], okraje["bottom"]
    aw, ah = max(1.0, uw - levy - pravy), max(1.0, uh - horni - dolni)
    pw, ph = max(1e-3, pw), max(1e-3, ph)
    if meritko == "original":
        sx = sy = 1.0
    elif meritko == "stretch_to_fit":
        sx, sy = aw / pw, ah / ph
    else:
        sx = sy = min(aw / pw, ah / ph)
    cw, ch = pw * sx, ph * sy
    if pozice == "snug_against_binding_edge" and recto is not None:
        x = levy if recto else uw - pravy - cw
    else:
        x = levy + (aw - cw) / 2.0
    y = horni + (ah - ch) / 2.0
    if recto is not None and creep:
        x += -creep if recto else creep          # posun směrem ke hřbetu
    a = _bunka_na_arch(x, y, uhel, sw, sh)
    b = _bunka_na_arch(x + cw, y + ch, uhel, sw, sh)
    od_hrbetu = x if (recto is None or recto) else uw - (x + cw)
    return {
        "rect": (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])),
        "sx": sx, "sy": sy, "w": cw, "h": ch,
        "od_hrbetu": od_hrbetu, "shora": y, "od_predni": (uw - x - cw) if (recto is None or recto) else x,
        "zdola": uh - y - ch, "otoceno": uhel in (90, 270),
    }


# =========================================================================== značky
_BARVY = {"fold": (0.15, 0.45, 0.85), "cut": (0.35, 0.35, 0.40), "spine": (0.80, 0.20, 0.55),
          "sew": (0.85, 0.15, 0.15), "sig": (0.0, 0.0, 0.0)}


def _usecky_hrbetu(obl: Oblast) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    return list(obl.ohyby[-1]["usecky"]) if obl.ohyby else []


def _cara_usecky(a: tuple[int, int], b: tuple[int, int], sw: float, sh: float,
                 ) -> tuple[tuple[float, float], tuple[float, float], bool]:
    """Úsečka ohybu mezi sousedními buňkami (ve výchozím pohledu líce). Třetí údaj:
    True = svislá čára."""
    if a[0] == b[0]:                                  # stejný řádek -> svislá čára
        x = max(a[1], b[1]) * sw
        return (x, a[0] * sh), (x, (a[0] + 1) * sh), True
    y = max(a[0], b[0]) * sh
    return (a[1] * sw, y), ((a[1] + 1) * sw, y), False


def _zrcadli(bod: tuple[float, float], plocha: str, roz: Rozlozeni) -> tuple[float, float]:
    if plocha == "front":
        return bod
    if roz.preklopeni == "svisla":
        return roz.arch_w - bod[0], bod[1]
    return bod[0], roz.arch_h - bod[1]


def kresli_znacky(page, roz: Rozlozeni, plocha: str, znacky: dict, arch: Arch,
                  pocet_podpisu: int) -> None:
    """Vektorové značky: ohyby, ořez, hranice hřbetu, pořadí složek a šití."""
    if not any((znacky.get("foldlines"), znacky.get("cutlines"), znacky.get("spineBounds"),
                znacky.get("signatureOrder"), znacky.get("sewing", {}).get("povoleno"))):
        return
    import pymupdf
    sw, sh = roz.sw, roz.sh
    sh_ = page.new_shape()

    def cara(p1, p2, barva, sirka, dash=None):
        a, b = _zrcadli(p1, plocha, roz), _zrcadli(p2, plocha, roz)
        sh_.draw_line(pymupdf.Point(*a), pymupdf.Point(*b))
        sh_.finish(color=barva, width=sirka, dashes=dash, closePath=False)

    for o_idx, obl in enumerate(roz.oblasti):
        if znacky.get("foldlines"):
            videne = set()
            for oh in obl.ohyby:
                for a, b in oh["usecky"]:
                    p1, p2, _ = _cara_usecky(a, b, sw, sh)
                    klic = (p1, p2)
                    if klic not in videne:
                        videne.add(klic)
                        cara(p1, p2, _BARVY["fold"], 0.6, "[5 3] 0")
        if znacky.get("cutlines"):
            if roz.klasicky:                      # ořezové značky v rozích buněk
                d = min(12.0, sw / 6, sh / 6)
                for r in range(roz.radky + 1):
                    for c in range(roz.sloupce + 1):
                        x, y = c * sw, r * sh
                        for dx in ((-d, 0) if c == roz.sloupce else (0, d) if c == 0 else (-d, d)):
                            cara((x, y), (x + dx, y), _BARVY["cut"], 0.4)
                        for dy in ((-d, 0) if r == roz.radky else (0, d) if r == 0 else (-d, d)):
                            cara((x, y), (x, y + dy), _BARVY["cut"], 0.4)
            else:                                 # hranice oblastí (složek)
                x0, y0 = obl.c0 * sw, obl.r0 * sh
                x1, y1 = (obl.c0 + obl.sirka) * sw, (obl.r0 + obl.vyska) * sh
                for (p1, p2) in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
                                 ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
                    cara(p1, p2, _BARVY["cut"], 0.5, "[2 2] 0")
        usecky = _usecky_hrbetu(obl)
        if znacky.get("spineBounds"):
            for a, b in usecky:
                p1, p2, _ = _cara_usecky(a, b, sw, sh)
                cara(p1, p2, _BARVY["spine"], 1.1)
        podpis_c = arch.podpis + (o_idx if not roz.klasicky else 0)
        if znacky.get("signatureOrder") and not roz.jednostranne:
            kroku = max(2, min(12, pocet_podpisu))
            for a, b in usecky:
                p1, p2, svisla = _cara_usecky(a, b, sw, sh)
                delka = (p2[1] - p1[1]) if svisla else (p2[0] - p1[0])
                t = ((podpis_c % kroku) + 0.5) / kroku
                vyska_znacky = delka / kroku * 0.8
                if svisla:
                    st = (p1[0], p1[1] + t * delka)
                    r1, r2 = (st[0] - 3, st[1] - vyska_znacky / 2), (st[0] + 3, st[1] + vyska_znacky / 2)
                else:
                    st = (p1[0] + t * delka, p1[1])
                    r1, r2 = (st[0] - vyska_znacky / 2, st[1] - 3), (st[0] + vyska_znacky / 2, st[1] + 3)
                m1, m2 = _zrcadli(r1, plocha, roz), _zrcadli(r2, plocha, roz)
                sh_.draw_rect(pymupdf.Rect(min(m1[0], m2[0]), min(m1[1], m2[1]),
                                           max(m1[0], m2[0]), max(m1[1], m2[1])))
                sh_.finish(color=_BARVY["sig"], fill=_BARVY["sig"], width=0.2)
        sew = znacky.get("sewing") or {}
        if sew.get("povoleno") and not roz.jednostranne:
            for a, b in usecky:
                p1, p2, svisla = _cara_usecky(a, b, sw, sh)
                delka = (p2[1] - p1[1]) if svisla else (p2[0] - p1[0])
                okraj = min(sew["okrajPt"], delka / 2.0)
                n = sew["pocetBodu"]
                body = [okraj + (delka - 2 * okraj) * (i / (n - 1) if n > 1 else 0.5) for i in range(n)]
                for t in body:
                    for odsazeni, sirka in ((0.0, 1.0),) + (
                            ((-sew["sirkaPaskyPt"] / 2, 0.6), (sew["sirkaPaskyPt"] / 2, 0.6))
                            if sew["sirkaPaskyPt"] > 0 else ()):
                        tt = t + odsazeni
                        if not 0 <= tt <= delka:
                            continue
                        if svisla:
                            cara((p1[0] - 6, p1[1] + tt), (p1[0] + 6, p1[1] + tt), _BARVY["sew"], sirka)
                        else:
                            cara((p1[0] + tt, p1[1] - 6), (p1[0] + tt, p1[1] + 6), _BARVY["sew"], sirka)
    sh_.commit()


# =========================================================================== kreslení archů
class Zdroj:
    """Otevřené zdrojové PDF s mezipamětí rozměrů stran."""

    def __init__(self, cesta: str | Path):
        import pymupdf
        self.doc = pymupdf.open(str(cesta))
        if self.doc.needs_pass:
            raise ValueError("PDF je chráněné heslem.")
        self.n = self.doc.page_count
        self._rozmery: dict[int, tuple[float, float]] = {}

    def rozmer(self, i: int) -> tuple[float, float]:
        if i not in self._rozmery:
            r = self.doc[i].rect
            self._rozmery[i] = (max(1.0, r.width), max(1.0, r.height))
        return self._rozmery[i]

    def zavri(self) -> None:
        self.doc.close()


def _umisti(page, zdroj: Zdroj, pno: int, pol: Polozka, roz: Rozlozeni, ns: dict) -> None:
    import pymupdf
    pre = uhel_zdrojove_stranky(ns["zdrojOtaceni"], pno + 1)
    w, h = zdroj.rozmer(pno)
    pw, ph = (h, w) if pre in (90, 270) else (w, h)
    g = geometrie_stranky(pw, ph, roz.sw, roz.sh, pol.uhel, pol.recto, ns["okraje"],
                          ns["meritkoStranky"], ns["poziceStranky"], pol.creep)
    x0, y0, x1, y1 = g["rect"]
    ox, oy = pol.bunka[1] * roz.sw, pol.bunka[0] * roz.sh
    rect = pymupdf.Rect(ox + x0, oy + y0, ox + x1, oy + y1)
    bunka = pymupdf.Rect(ox, oy, ox + roz.sw, oy + roz.sh)
    uhel = (pol.uhel + pre) % 360
    clip = None
    vis = rect & bunka
    if rect.width > 0 and rect.height > 0 and (vis.width < rect.width - 0.01
                                               or vis.height < rect.height - 0.01):
        if vis.is_empty:
            return
        fx0, fy0 = (vis.x0 - rect.x0) / rect.width, (vis.y0 - rect.y0) / rect.height
        fx1, fy1 = (vis.x1 - rect.x0) / rect.width, (vis.y1 - rect.y0) / rect.height
        # zpět do zdrojové stránky (před otočením o `pol.uhel` a `pre`)
        if uhel == 90:
            u0, u1, v0, v1 = fy0, fy1, 1 - fx1, 1 - fx0
        elif uhel == 180:
            u0, u1, v0, v1 = 1 - fx1, 1 - fx0, 1 - fy1, 1 - fy0
        elif uhel == 270:
            u0, u1, v0, v1 = 1 - fy1, 1 - fy0, fx0, fx1
        else:
            u0, u1, v0, v1 = fx0, fx1, fy0, fy1
        sr = zdroj.doc[pno].rect
        clip = pymupdf.Rect(sr.x0 + u0 * sr.width, sr.y0 + v0 * sr.height,
                            sr.x0 + u1 * sr.width, sr.y0 + v1 * sr.height)
        rect = vis
    page.show_pdf_page(rect, zdroj.doc, pno, rotate=(-uhel) % 360, keep_proportion=False,
                       clip=clip, overlay=True)


def kresli_stranu(doc, zdroj: Zdroj, plan: Plan, arch: Arch, plocha: str, ns: dict) -> None:
    roz = plan.rozlozeni
    page = doc.new_page(width=roz.arch_w, height=roz.arch_h)
    for pol in (arch.lic if plocha == "front" else arch.rub):
        if pol.stranka is None:
            continue
        src = plan.sekvence[pol.stranka]
        if src is None:
            continue
        _umisti(page, zdroj, src, pol, roz, ns)
    kresli_znacky(page, roz, plocha, ns["znacky"], arch, plan.podpisu)


# =========================================================================== generování
def zkontroluj_pdf(cesta: str | Path) -> int:
    """Ověří, že soubor je PDF (hlavička %PDF-), a vrátí počet stran."""
    with open(cesta, "rb") as f:
        if not f.read(1024).lstrip(b"\xef\xbb\xbf\r\n\t ").startswith(b"%PDF-"):
            raise ValueError("Soubor není PDF (chybí hlavička %PDF-).")
    import pymupdf
    try:
        doc = pymupdf.open(str(cesta))
    except Exception as exc:  # noqa: BLE001 - poškozené PDF hlásí různé výjimky
        raise ValueError("PDF se nepodařilo otevřít (poškozený soubor).") from exc
    try:
        if doc.needs_pass:
            raise ValueError("PDF je chráněné heslem.")
        n = doc.page_count
    finally:
        doc.close()
    if n < 1:
        raise ValueError("PDF neobsahuje žádné stránky.")
    if n > MAX_STRAN_ZDROJE:
        raise ValueError(f"PDF má příliš mnoho stran (maximum je {MAX_STRAN_ZDROJE}).")
    return n


def _poradi_tisku(pocet_stran: int, typ_tisku: str) -> list[int]:
    """Při jednostranném tisku nejdřív všechny líce, pak všechny rubů."""
    if typ_tisku != "single":
        return list(range(pocet_stran))
    return list(range(0, pocet_stran, 2)) + list(range(1, pocet_stran, 2))


def _kresli_arch_do(doc, zdroj: Zdroj, plan: Plan, arch: Arch, ns: dict) -> None:
    kresli_stranu(doc, zdroj, plan, arch, "front", ns)
    if not plan.rozlozeni.jednostranne:
        kresli_stranu(doc, zdroj, plan, arch, "back", ns)


def generuj(zdroj_cesta: str | Path, ns: dict, adresar: Path, zaklad: str = "kniha", *,
            archy: list[int] | None = None, prubeh: Callable[[int, int, str], None] | None = None,
            zrusit=None) -> dict:
    """Vygeneruje PDF se zlomem do `adresar`.

    Vrací {"agregat": Path | None, "slozky": [Path, ...], "varovani": [...], "plan": Plan}.
    `archy` (0-indexované) omezí výstup na vybrané archy (zkušební arch, náhled)."""
    import pymupdf
    zdroj = Zdroj(zdroj_cesta)
    try:
        plan = vytvor_plan(zdroj.n, ns)
        if not plan.archy:
            raise ValueError("Není co skládat: rozsah stránek je prázdný.")
        vybrane = [a for a in plan.archy if archy is None or a.index in set(archy)]
        celkem = len(vybrane)
        podle_podpisu: dict[int, list[Arch]] = {}
        for a in vybrane:
            podle_podpisu.setdefault(a.podpis if plan.rozlozeni.klasicky else 0, []).append(a)
        if not plan.rozlozeni.klasicky:      # malá rozvržení: jedna „složka" = celý arch
            podle_podpisu = {a.index: [a] for a in vybrane}
        soubory: list[Path] = []
        hotovo = 0
        for poradi, (_, skupina) in enumerate(sorted(podle_podpisu.items()), start=1):
            doc = pymupdf.open()
            for a in skupina:
                if zrusit is not None and zrusit.is_set():
                    doc.close()
                    raise InterruptedError("Generování bylo zrušeno.")
                _kresli_arch_do(doc, zdroj, plan, a, ns)
                hotovo += 1
                if prubeh:
                    prubeh(hotovo, celkem, f"Arch {hotovo} z {celkem}")
            if ns["typTisku"] == "single" and not plan.rozlozeni.jednostranne:
                doc.select(_poradi_tisku(doc.page_count, "single"))
            cesta = adresar / f"{zaklad}_slozka_{poradi:02d}.pdf"
            doc.save(str(cesta), garbage=3, deflate=True)
            doc.close()
            soubory.append(cesta)
        agregat = None
        if ns["rezimVystupu"] in ("both", "aggregated") or archy is not None:
            agregat = adresar / f"{zaklad}_zlom.pdf"
            if len(soubory) == 1:
                agregat.write_bytes(soubory[0].read_bytes())
                if ns["rezimVystupu"] == "aggregated" or archy is not None:
                    soubory[0].unlink(missing_ok=True)
                    soubory = []
            else:
                spoj = pymupdf.open()
                for s in soubory:
                    with pymupdf.open(str(s)) as d:
                        spoj.insert_pdf(d)
                spoj.save(str(agregat), garbage=3, deflate=True)
                spoj.close()
                if ns["rezimVystupu"] == "aggregated" or archy is not None:
                    for s in soubory:
                        s.unlink(missing_ok=True)
                    soubory = []
        return {"agregat": agregat, "slozky": soubory, "varovani": plan.varovani, "plan": plan}
    finally:
        zdroj.zavri()


def nahled_archu(zdroj_cesta: str | Path, ns: dict, indexy: list[int],
                 sirka_px: int = 620) -> list[dict]:
    """Vykreslí vybrané archy (líc i rub) jako JPEG v base64 pro náhled v aplikaci."""
    import base64

    import pymupdf
    zdroj = Zdroj(zdroj_cesta)
    try:
        plan = vytvor_plan(zdroj.n, ns)
        doc = pymupdf.open()
        popisky: list[tuple[int, str]] = []
        for a in plan.archy:
            if a.index in set(indexy):
                kresli_stranu(doc, zdroj, plan, a, "front", ns)
                popisky.append((a.index + 1, "líc"))
                if not plan.rozlozeni.jednostranne:
                    kresli_stranu(doc, zdroj, plan, a, "back", ns)
                    popisky.append((a.index + 1, "rub"))
        out = []
        for page, (cislo, strana) in zip(doc, popisky, strict=True):
            z = sirka_px / page.rect.width
            pix = page.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False)
            out.append({"arch": cislo, "strana": strana, "sirka": pix.width, "vyska": pix.height,
                        "dataUrl": "data:image/jpeg;base64,"
                                   + base64.b64encode(pix.tobytes("jpeg", jpg_quality=78)).decode("ascii")})
        doc.close()
        return out
    finally:
        zdroj.zavri()


def vyber_archu_pro_nahled(ns: dict, celkem_archu: int) -> tuple[list[int], list[str]]:
    nah = ns["nahled"]
    if celkem_archu <= 0:
        return [], []
    if nah["rezim"] == "all":
        return list(range(min(celkem_archu, 40))), (
            [f"Náhled všech archů je omezen na prvních 40 z {celkem_archu}."] if celkem_archu > 40 else [])
    idx, var = rozparsuj_cisla(nah["vybraneArchy"], celkem_archu, max_polozek=MAX_VYBRANYCH_ARCHU_NAHLEDU)
    if not idx:
        idx = list(range(min(2, celkem_archu)))
    seen: list[int] = []
    for i in idx:
        if i not in seen:
            seen.append(i)
    return seen[:MAX_VYBRANYCH_ARCHU_NAHLEDU], var


# =========================================================================== informace a návod
def _smer_text(o: dict, nad: bool) -> str:
    cast = {"top": "horní polovinu", "bottom": "dolní polovinu",
            "left": "levou polovinu", "right": "pravou polovinu"}[o["klapka"]]
    kam = {"top": "dolů", "bottom": "nahoru", "left": "doprava", "right": "doleva"}[o["klapka"]]
    return f"{cast} sklopte {kam} {'přes vršek hromádky' if nad else 'pod hromádku (dozadu)'}"


def navod_skladani(roz: Rozlozeni) -> list[str]:
    """Text skládání vygenerovaný ze stejného programu ohybů, ze kterého je spočtený zlom."""
    if roz.styl == STYL_ZINE:
        return ["Jednostranný tisk. Arch přeložte na polovinu po delší ose, uprostřed nařízněte "
                "krátkou štěrbinu podél ohybu a složte do knížky o 8 stranách (stránka 1 vpravo dole). "
                "Stránky nad 8 se nepoužijí."]
    kroky: list[str] = ["Arch položte první tištěnou stranou (líc) nahoru, stránky čtěte tak, "
                        "jak jsou vytištěny."]
    if roz.klasicky:
        obl = roz.oblasti[0]
        for i, o in enumerate(obl.ohyby, start=1):
            kroky.append(f"{i}. ohyb: {_smer_text(o, o['nad'])}.")
        kroky.append("Poslední ohyb je hřbet; ostatní ohyby po složení rozřízněte (ořez hlavy, "
                     "patky a přední hrany).")
        return kroky
    kroky.append("Rozřízněte arch podél vyznačených oblastí (řady nebo bloky); každá oblast je "
                 "jedna složka.")
    obl = roz.oblasti[0]
    kroky.append("V každé oblasti složte folia do harmoniky (střídavě dopředu a dozadu), "
                 "potom přeložte uprostřed folií (hřbet) tak, aby se shodovaly středy folií.")
    kroky.append("Středy folií srovnávejte přesně; šikmý tisk může strany posunout.")
    if roz.oblasti and len(roz.oblasti) > 1:
        kroky.append(f"Z jednoho archu vzniká {len(roz.oblasti)} složek "
                     f"({', '.join(str(o.bunek // 2) for o in roz.oblasti)} folií).")
    del obl
    return kroky


def spocitej_info(pocet_zdroj: int, ns: dict, rozmer_prvni: tuple[float, float] | None = None) -> dict:
    """Rychlý přepočet bez kreslení: Signature Info, rozměry archu a umístění stránky."""
    plan = vytvor_plan(pocet_zdroj, ns)
    roz = plan.rozlozeni
    obl = roz.oblasti[0]
    if roz.klasicky:
        archu = len(plan.archy)
        usporadani = list(plan.slozky)
    else:
        archu = len(plan.archy)
        usporadani = list(plan.slozky)
    fly = 0 if roz.jednostranne else ns["flyleafs"] * 4
    rozmery = {
        "archW": round(roz.arch_w, 2), "archH": round(roz.arch_h, 2),
        "radky": roz.radky, "sloupce": roz.sloupce,
        "bunkaW": round(roz.sw, 2), "bunkaH": round(roz.sh, 2),
        "stranNaArch": roz.stran_na_arch,
        "mrizka": f"{roz.radky} řádků × {roz.sloupce} sloupců",
        "jednostranne": roz.jednostranne,
        "otoceno": any(v["uhel"]["front"] in (90, 270) for v in obl.vrstvy),
    }
    if rozmer_prvni:
        w, h = rozmer_prvni
        pre = uhel_zdrojove_stranky(ns["zdrojOtaceni"], 1)
        if pre in (90, 270):
            w, h = h, w
        v = obl.vrstvy[0]
        g = geometrie_stranky(w, h, roz.sw, roz.sh, v["uhel"]["front"],
                              None if roz.jednostranne else True, ns["okraje"],
                              ns["meritkoStranky"], ns["poziceStranky"])
        rozmery["zdroj"] = [round(w, 2), round(h, 2)]
        rozmery["naStrance"] = [round(g["w"], 2), round(g["h"], 2)]
        rozmery["meritko"] = [round(g["sx"], 3), round(g["sy"], 3)]
        rozmery["odsazeni"] = {"odHrbetu": round(g["od_hrbetu"], 2), "shora": round(g["shora"], 2),
                               "odPredniHrany": round(g["od_predni"], 2), "zdola": round(g["zdola"], 2)}
    return {
        "signatureInfo": {
            "processed_pdf_pages": plan.zdroj_stran_zpracovano,
            "flyleaf_pages": fly,
            "total_pages": plan.celkem_stran,
            "total_sheets": archu,
            "number_of_signatures": plan.podpisu,
            "signature_arrangement": usporadani,
            "arrangement_unit": "folií" if not roz.klasicky else "archů",
        },
        "rozmery": rozmery,
        "navod": navod_skladani(roz),
        "poznamky": roz.poznamky,
        "varovani": plan.varovani,
    }


def rozmer_prvni_stranky(cesta: str | Path) -> tuple[float, float] | None:
    """Rozměry první stránky PDF v bodech (nebo None, když ji nelze načíst)."""
    import pymupdf
    try:
        with pymupdf.open(str(cesta)) as doc:
            if doc.page_count < 1:
                return None
            r = doc[0].rect
            return float(r.width), float(r.height)
    except (RuntimeError, ValueError, OSError):
        return None


VESTAVENE_PRESETY_ZLOMU: dict[str, dict] = {
    "Knížka A5 z archů A4 (Folio, složky po 4 archy)": {
        "papir": "A4", "stylZlomu": "folio", "slozky": {"format": "standard", "standardniDelka": 4},
        "flyleafs": 1},
    "Quarto na A4 (složky po 2 archy, značky šití)": {
        "papir": "A4", "stylZlomu": "quarto", "slozky": {"format": "standard", "standardniDelka": 2},
        "znacky": {"foldlines": True, "spineBounds": True, "signatureOrder": True,
                   "sewing": {"povoleno": True, "okrajPt": 72, "pocetBodu": 3, "sirkaPaskyPt": 36}}},
    "Octavo na A3 (jedna složka z archu)": {
        "papir": "A3", "stylZlomu": "octavo", "slozky": {"format": "standard", "standardniDelka": 1},
        "znacky": {"foldlines": True, "cutlines": True}},
}


def sanitizuj_predvolbu_zlomu(d: dict) -> dict:
    """Uložitelná část nastavení (bez zdroje, rozsahu a náhledu, které patří ke konkrétní knize)."""
    ns = sanitizuj_nastaveni(d)
    for klic in ("zdroj", "nahled", "rozsahStranek", "prazdnePozice"):
        ns.pop(klic, None)
    return ns
