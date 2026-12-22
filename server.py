#!/usr/bin/env python3
"""FolioRestorer - lokální webové rozhraní.

Spustí na tomto počítači malý HTTP server (jen na 127.0.0.1) a otevře ho v
prohlížeči. Veškeré zpracování probíhá lokálně, žádná data se nikam neposílají.
Používá jen standardní knihovnu Pythonu + jádro folio_restorer.py.
"""
from __future__ import annotations

import argparse
import atexit
import base64
import contextlib
import copy
import html as html_mod
import json
import math
import mimetypes
import multiprocessing
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import cv2

import folio_restorer as fr
import imposition

KOREN = Path(__file__).resolve().parent
STATICKE = KOREN / "static"
MAX_VELIKOST_SOUBORU = 8 * 1024**3  # 8 GB na jeden nahrávaný soubor
PRAVDIVOSTNI_VYJIMKY = ("nedelit", "original", "puvodni_ilustrace")  # příznaky stránky
MAX_STRAN = 10_000  # nejvyšší počet stránek v jedné relaci
MAX_MINIATUR = 3000  # strop počtu miniatur v paměti (nejstarší se zahazují)
MAX_CELKEM_NAHRANO = 32 * 1024**3  # 32 GB na všechny soubory v jedné relaci
REZERVA_MISTA = 2 * 1024**3  # tolik volného místa musí na disku vždy zbýt
MAX_VELIKOST_JSON = 1024 * 1024
MAX_ZAHOZENI_TELA = 64 * 1024**2  # větší odmítnutá těla se nečtou, jen se zavře spojení
CASOVY_LIMIT_BEZ_PINGU = 600  # s; po zavření prohlížeče se server sám ukončí
STARE_SLOZKY_S = 24 * 3600  # osiřelé dočasné složky starší než 24 h se při startu mažou
PLATNOST_LISTKU_S = 60  # jednorázový lístek ke stažení PDF
MAX_TAHU_NA_LIST = 500
MAX_BODU_V_TAHU = 3000
MAX_PRESETU = 50
PRESETY_PUVODNI_UMISTENI = KOREN / "presety.json"  # starší verze ukládaly vedle programu
MAX_SOUBEZNYCH_NAHRAVANI = 4
MAX_VELIKOST_ZLOM_VSTUPU = 4 * 1024**3  # vlastní PDF pro knihařský zlom

# Obsah stránky smí pocházet jen z tohoto serveru (žádné inline skripty ani styly)
HLAVICKA_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; "
    "script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)

# Výchozí body pro ladění - uživatel si je může upravit a uložit vlastní
VESTAVENE_PRESETY = {
    "Výchozí": dict(odzlouteni=90, jas=248, jadro=51, bleed=85, prah=175, ilustrace=40,
                    dvoustrany=True, deskew=True, cernobile=False, narovnat=True),
    "Silně zažloutlý dřevitý papír": dict(
        odzlouteni=100, jas=250, jadro=61, bleed=90, prah=170, ilustrace=60,
        dvoustrany=True, deskew=True, cernobile=False, narovnat=True),
    "Tenký papír s prosvítáním": dict(
        odzlouteni=85, jas=250, jadro=51, bleed=100, prah=150, ilustrace=40,
        dvoustrany=True, deskew=True, cernobile=False, narovnat=True),
    "Zachovat historickou patinu": dict(
        odzlouteni=35, jas=236, jadro=51, bleed=45, prah=190, ilustrace=0,
        dvoustrany=True, deskew=True, cernobile=False, narovnat=True),
}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
}


# ------------------------------------------------------------------------------
# Pomocné funkce
# ------------------------------------------------------------------------------
def bezpecny_nazev(nazev: str, max_delka: int = 120) -> str:
    """Odstraní z názvu cestu a znaky nepovolené na Windows (diakritika zůstává)."""
    nazev = Path(nazev.replace("\\", "/")).name
    nazev = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nazev).strip(" .") or "soubor"
    if len(nazev) > max_delka:
        pripona = Path(nazev).suffix[:10]
        nazev = nazev[: max_delka - len(pripona)] + pripona
    return nazev


def _cislo(d: dict, klic: str, vychozi: float, minimum: float, maximum: float) -> float:
    try:
        hodnota = float(d.get(klic, vychozi))
    except (TypeError, ValueError):
        hodnota = vychozi
    if not math.isfinite(hodnota):  # NaN / Infinity z JSON
        hodnota = vychozi
    return max(minimum, min(maximum, hodnota))


def _cislo_listu(hodnota) -> int:
    """Číslo listu dvoustrany (0 = levý, 1 = pravý); cokoli jiného se ořízne."""
    try:
        v = float(hodnota)
    except (TypeError, ValueError):
        return 0
    return int(max(0.0, min(1.0, v))) if math.isfinite(v) else 0


def _rohy_listu(hodnota) -> list | None:
    """Zkontroluje čtyři rohy listu [[x, y] × 4] v rozmezí 0–1; jinak None (= bez rohů)."""
    if not isinstance(hodnota, list) or len(hodnota) != 4:
        return None
    vysledek = []
    for bod in hodnota:
        if not isinstance(bod, (list, tuple)) or len(bod) != 2:
            return None
        try:
            x, y = float(bod[0]), float(bod[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        vysledek.append([min(1.0, max(0.0, x)), min(1.0, max(0.0, y))])
    return vysledek


def _otoceni(hodnota, vychozi: int = 0) -> int:
    """Zaokrouhlí libovolný úhel (i záporný) na nejbližší násobek 90° v rozsahu 0-270."""
    try:
        v = float(hodnota)
    except (TypeError, ValueError):
        return vychozi
    if not math.isfinite(v):
        return vychozi
    v = max(-3600.0, min(3600.0, v))
    return (int(math.floor(v / 90.0 + 0.5)) * 90) % 360


def adresar_nastaveni() -> Path:
    """Uživatelská složka pro předvolby (zapisovatelná i při instalaci do Program Files)."""
    vlastni = os.environ.get("FOLIO_CONFIG_DIR")
    if vlastni:
        return Path(vlastni)
    if os.name == "nt":
        zaklad = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        zaklad = Path.home() / "Library" / "Application Support"
    else:
        zaklad = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return zaklad / "FolioRestorer"


def soubor_presetu() -> Path:
    return adresar_nastaveni() / "presety.json"


def _text(hodnota, max_delka: int) -> str:
    """Bezpečný jednořádkový text (bez řídicích znaků, omezené délky)."""
    if not isinstance(hodnota, str):
        return ""
    return re.sub(r"[\x00-\x1f\x7f]", " ", hodnota).strip()[:max_delka]


def sanitizuj_preset(d: dict) -> dict:
    """Zkontroluje hodnoty předvolby a ořízne je na povolené rozsahy."""
    return {
        "odzlouteni": int(_cislo(d, "odzlouteni", 90, 0, 100)),
        "jas": int(_cislo(d, "jas", 248, 210, 255)),
        "jadro": int(_cislo(d, "jadro", 51, 21, 101)) | 1,
        "bleed": int(_cislo(d, "bleed", 85, 0, 100)),
        "prah": int(_cislo(d, "prah", 175, 130, 220)),
        "ilustrace": int(_cislo(d, "ilustrace", 0, 0, 100)),
        "dvoustrany": bool(d.get("dvoustrany", True)),
        "deskew": bool(d.get("deskew", True)),
        "cernobile": bool(d.get("cernobile", False)),
        "narovnat": bool(d.get("narovnat", True)),
        "desky": bool(d.get("desky", True)),
        "steny": bool(d.get("steny", True)),
    }


def sestav_nastaveni(d: dict) -> dict:
    """Převede (nedůvěryhodný) vstup z prohlížeče na bezpečné parametry čištění."""
    jadro = int(_cislo(d, "jadro", 51, 21, 101)) | 1  # vždy liché
    return {
        "dpi": int(_cislo(d, "dpi", 250, 72, 600)),
        "kvalita": int(_cislo(d, "kvalita", 88, 50, 98)),
        "rozdelit": bool(d.get("dvoustrany", True)),
        "orez": bool(d.get("orez", False)),
        "narovnat": bool(d.get("narovnat", True)),
        "sjednotit": bool(d.get("sjednotit", False)),
        "metadata": {
            "nazev": _text(d.get("nazev_dila"), 200),
            "autor": _text(d.get("autor"), 200),
            "rok": _text(d.get("rok"), 30),
        },
        "parametry": {
            "sila_odzlouteni": _cislo(d, "odzlouteni", 90, 0, 100) / 100.0,
            "sila_bleed_through": _cislo(d, "bleed", 85, 0, 100) / 100.0,
            "prah_bleed_through": _cislo(d, "prah", 175, 100, 240),
            "sila_ilustraci": _cislo(d, "ilustrace", 40, 0, 100) / 100.0,
            "velikost_jadra": jadro,
            "cilovy_jas_papiru": int(_cislo(d, "jas", 248, 210, 255)),
            "meritko_pozadi": 0.25,
            "povolit_deskew": bool(d.get("deskew", True)),
            "zachovat_barvy": not bool(d.get("cernobile", False)),
            "rozpoznat_desky": bool(d.get("desky", True)),
            "odstranit_steny": bool(d.get("steny", True)),
        },
    }


def jpeg_base64(img, kvalita: int = 90) -> str:
    uspech, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), kvalita])
    if not uspech:
        raise RuntimeError("Nepodařilo se zakódovat náhled.")
    return base64.b64encode(buf.tobytes()).decode("ascii")


class ChybaPozadavku(Exception):
    def __init__(self, zprava: str, kod: int = 400):
        super().__init__(zprava)
        self.kod = kod


# ------------------------------------------------------------------------------
# Stav aplikace
# ------------------------------------------------------------------------------
class ExportJob:
    """Stav jednoho exportu. Zápisy i snímek stavu jdou přes zámek, takže prohlížeč
    nikdy neuvidí napůl přepsaný stav (např. 'hotovo' se starou zprávou)."""

    def __init__(self, vystup: Path):
        self._zamek = threading.Lock()
        self.stav = "bezi"  # bezi | hotovo | chyba | zruseno
        self.aktualni = 0
        self.celkem = 0
        self.zprava = "Inicializuji..."
        self.varovani: list[str] = []
        self.chyba: str | None = None
        self.vystup = vystup
        self.nazev_vychozi = "vycistena_kniha.pdf"
        self.pocet_stran = 0
        self.zbyva_s: int | None = None
        self.start = time.monotonic()
        self.zrusit = threading.Event()

    def nastav(self, **zmeny):
        with self._zamek:
            for klic, hodnota in zmeny.items():
                setattr(self, klic, hodnota)

    def nastav_pokud_bezi(self, **zmeny) -> bool:
        """Změní stav jen dokud export běží (nepřepíše konečný výsledek)."""
        with self._zamek:
            if self.stav != "bezi":
                return False
            for klic, hodnota in zmeny.items():
                setattr(self, klic, hodnota)
            return True

    def jako_dict(self) -> dict:
        with self._zamek:
            return {
                "stav": self.stav,
                "aktualni": self.aktualni,
                "celkem": self.celkem,
                "zprava": self.zprava,
                "varovani": list(self.varovani),
                "chyba": self.chyba,
                "pocet_stran": self.pocet_stran,
                "zbyva_s": self.zbyva_s,
            }


class Aplikace:
    def __init__(self, port: int):
        self.port = port
        self.token = secrets.token_urlsafe(24)
        self.pracovni = Path(tempfile.mkdtemp(prefix="foliorestorer_web_"))
        (self.pracovni / "vstupy").mkdir()
        (self.pracovni / "vystup").mkdir()
        (self.pracovni / "zlom").mkdir()
        self.dotkni()
        self.zamek = threading.RLock()
        self.soubory: list[dict] = []   # nahrané soubory: id, nazev, cesta, velikost
        self.strany: list[dict] = []    # pořadí stránek v exportu (po změnách uživatele)
        self.dalsi_id_souboru = 1
        self.dalsi_id_strany = 1
        self.rezervovano = 0  # bajty právě nahrávaných souborů (rezervace kapacity)
        self.nahravani_sem = threading.BoundedSemaphore(MAX_SOUBEZNYCH_NAHRAVANI)
        self.export: ExportJob | None = None
        self.listky: dict[str, tuple[float, ExportJob]] = {}
        self.nahledy = threading.Semaphore(2)
        self.miniatury_sem = threading.Semaphore(2)
        self.miniatury: dict[tuple[int, int], bytes] = {}
        self.presety_zamek = threading.Lock()
        self.zlom_vstup: dict | None = None   # vlastní PDF pro knihařský zlom
        self.zlom_job: ExportJob | None = None
        self.zlom_nahledy = threading.Semaphore(1)
        self.zlom_rozmery: dict = {}
        self.ocr = fr.zjisti_tesseract()
        self.posledni_ping = time.monotonic()
        self.ping_videny = False
        self.server: ThreadingHTTPServer | None = None
        self._uklizeno = False

    def dotkni(self):
        """Značka 'jsem naživu' - podle ní se při dalším startu pozná osiřelá složka."""
        try:
            (self.pracovni / ".alive").touch()
        except OSError:  # nosec B110 - selhání dotyku značky není kritické
            pass

    # --- pomocné ---
    def bezici_export(self) -> ExportJob | None:
        """Aktuální export, pokud běží (referenci čte jen jednou, bez souběhu)."""
        with self.zamek:
            job = self.export
        return job if job is not None and job.stav == "bezi" else None

    def zaznamenej_ping(self):
        with self.zamek:
            self.posledni_ping = time.monotonic()
            self.ping_videny = True

    def sekundy_od_pingu(self) -> float | None:
        """Počet sekund od posledního pingu prohlížeče (None, pokud se ještě neozval)."""
        with self.zamek:
            if not self.ping_videny:
                return None
            return time.monotonic() - self.posledni_ping

    def stav_exportu(self) -> dict:
        with self.zamek:
            job = self.export
        return job.jako_dict() if job else {"stav": "zadny"}

    def export_bezi(self) -> bool:
        return self.bezici_export() is not None

    def ocisti_text(self, text: str) -> str:
        """Odstraní z textu chyby dočasné cesty (neprozradí adresáře uživatele)."""
        with self.zamek:
            soubory = list(self.soubory)
        for f in soubory:
            text = text.replace(f["cesta"].name, f["nazev"])
        for varianta in {str(self.pracovni), str(self.pracovni.resolve())}:
            text = text.replace(varianta, "…")
        return text

    def _zkontroluj_zmenu_seznamu(self):
        if self.export_bezi():
            raise ChybaPozadavku("Během exportu nelze měnit seznam stránek.", 409)

    def _strana(self, id_strany: int) -> dict:
        for s in self.strany:
            if s["id"] == id_strany:
                return s
        raise ChybaPozadavku("Stránka neexistuje.", 404)

    def int_id(self, hodnota) -> int:
        try:
            return int(hodnota)
        except (TypeError, ValueError) as exc:
            raise ChybaPozadavku("Neplatné ID stránky.") from exc

    def stav(self) -> dict:
        with self.zamek:
            try:
                uziti = shutil.disk_usage(self.pracovni)
                volne = uziti.free
            except OSError:
                volne = 0
            pouzito = sum(f["velikost"] for f in self.soubory)
            return {
                "verze": fr.VERZE,
                "strany": [
                    {
                        "id": s["id"],
                        "soubor": s["nazev"],
                        "cislo": s["idx"] + 1,
                        "nedelit": bool(s["vyjimky"].get("nedelit")),
                        "original": bool(s["vyjimky"].get("original")),
                        "puvodni_ilustrace": bool(s["vyjimky"].get("puvodni_ilustrace")),
                        "otocit": int(s["vyjimky"].get("otocit", 0)),
                        "retus": any(s["vyjimky"].get("retus", {}).values()),
                        "rohy": bool(s["vyjimky"].get("rohy")),
                    }
                    for s in self.strany
                ],
                "celkem": len(self.strany),
                "export": self.export.jako_dict() if self.export else None,
                "ocr": {"dostupne": self.ocr["dostupne"], "jazyky": self.ocr["jazyky"]},
                "misto": {
                    "volne": max(0, volne - REZERVA_MISTA),
                    "zbyva_limit": max(0, MAX_CELKEM_NAHRANO - pouzito),
                },
            }

    # --- soubory a stránky ---
    def uloz_soubor(self, nazev: str, rfile, delka: int):
        self._zkontroluj_zmenu_seznamu()
        if delka == 0:
            raise ChybaPozadavku("Soubor je prázdný (0 B) nebo chybí hlavička Content-Length.", 400)
        if delka < 0 or delka > MAX_VELIKOST_SOUBORU:
            raise ChybaPozadavku("Neplatná velikost souboru (maximum je 8 GB).", 413)

        with self.nahravani_sem:  # nejvýše několik souběžných nahrávání
            # Kapacita se REZERVUJE pod zámkem ještě před čtením těla požadavku;
            # souběžné požadavky tak nemohou limit překročit všechny najednou.
            with self.zamek:
                pouzito = sum(f["velikost"] for f in self.soubory)
                if pouzito + self.rezervovano + delka > MAX_CELKEM_NAHRANO:
                    raise ChybaPozadavku(
                        "Překročen celkový limit nahraných souborů (32 GB). "
                        "Exportujte část knihy nebo odeberte stránky.", 413)
                volne = shutil.disk_usage(self.pracovni).free
                if volne - self.rezervovano - delka < REZERVA_MISTA:
                    raise ChybaPozadavku(
                        f"Na disku není dost volného místa (po nahrání by zbylo méně než "
                        f"{REZERVA_MISTA // 1024**3} GB). "
                    "Uvolněte místo nebo nahrávejte po částech.", 507)
                self.rezervovano += delka
                id_souboru = self.dalsi_id_souboru
                self.dalsi_id_souboru += 1

            rezervace_drzena = True
            try:
                nazev = bezpecny_nazev(nazev)
                cesta = self.pracovni / "vstupy" / f"{id_souboru:05d}_{nazev}"

                zbyva = delka
                try:
                    with open(cesta, "wb") as f:
                        while zbyva > 0:
                            blok = rfile.read(min(1024 * 1024, zbyva))
                            if not blok:
                                raise ConnectionError("Přenos souboru byl přerušen.")
                            f.write(blok)
                            zbyva -= len(blok)
                except BaseException:  # úklid neúplného souboru; vždy se znovu vyhodí
                    cesta.unlink(missing_ok=True)
                    raise

                try:
                    polozky = fr.sestav_seznam_vstupu([str(cesta)])
                except Exception as exc:  # noqa: BLE001 - chyba se předá uživateli
                    cesta.unlink(missing_ok=True)
                    raise ChybaPozadavku(f"{nazev}: {self.ocisti_text(str(exc))}") from exc

                with self.zamek:
                    if len(self.strany) + len(polozky) > MAX_STRAN:
                        cesta.unlink(missing_ok=True)
                        # tělo už je přečtené, proto ne 413/507 (po nich se tělo zahazuje znovu)
                        raise ChybaPozadavku(
                            f"Překročen limit počtu stránek v relaci ({MAX_STRAN}).", 422)
                    self.soubory.append(
                        {"id": id_souboru, "nazev": nazev, "cesta": cesta, "velikost": delka})
                    for typ, cesta_zdroje, idx in polozky:
                        self.strany.append({
                            "id": self.dalsi_id_strany, "soubor_id": id_souboru, "nazev": nazev,
                            "typ": typ, "cesta": cesta_zdroje, "idx": idx, "vyjimky": {},
                        })
                        self.dalsi_id_strany += 1
                    self.rezervovano -= delka  # soubor se od teď počítá mezi nahrané
                    rezervace_drzena = False
            finally:
                if rezervace_drzena:
                    with self.zamek:
                        self.rezervovano -= delka

    def _odstran_osirele_soubory(self):
        pouzite = {s["soubor_id"] for s in self.strany}
        for f in list(self.soubory):
            if f["id"] not in pouzite:
                self.soubory.remove(f)
                f["cesta"].unlink(missing_ok=True)
        zive = {s["id"] for s in self.strany}
        for klic in [k for k in self.miniatury if k[0] not in zive]:
            self.miniatury.pop(klic, None)

    def smaz_strany(self, ids: list):
        self._zkontroluj_zmenu_seznamu()
        smazat = {self.int_id(i) for i in ids}
        with self.zamek:
            self.strany = [s for s in self.strany if s["id"] not in smazat]
            self._odstran_osirele_soubory()

    def vymaz_vse(self):
        self._zkontroluj_zmenu_seznamu()
        with self.zamek:
            self.strany.clear()
            self._odstran_osirele_soubory()

    def zmen_poradi(self, poradi: list):
        self._zkontroluj_zmenu_seznamu()
        nove = [self.int_id(i) for i in poradi]
        with self.zamek:
            podle_id = {s["id"]: s for s in self.strany}
            if len(nove) != len(set(nove)) or set(nove) != set(podle_id):
                raise ChybaPozadavku(
                    "Neplatné pořadí stránek (neodpovídá aktuálnímu seznamu).", 409)
            self.strany = [podle_id[i] for i in nove]

    def nastav_vyjimku(self, ids: list, zmena: dict):
        self._zkontroluj_zmenu_seznamu()
        cile = {self.int_id(i) for i in ids}
        with self.zamek:
            for s in self.strany:
                if s["id"] not in cile:
                    continue
                v = s["vyjimky"]
                puvodni_otoceni = int(v.get("otocit", 0))
                for klic in PRAVDIVOSTNI_VYJIMKY:
                    if klic in zmena:
                        v[klic] = bool(zmena[klic])
                if "otocit_o" in zmena:
                    v["otocit"] = (int(v.get("otocit", 0)) + _otoceni(zmena["otocit_o"])) % 360
                if "otocit" in zmena:
                    v["otocit"] = _otoceni(zmena["otocit"], int(v.get("otocit", 0)))
                if "rohy" in zmena:
                    rohy = _rohy_listu(zmena["rohy"])
                    if rohy:
                        v["rohy"] = rohy
                    else:
                        v.pop("rohy", None)
                for klic in [k for k, h in v.items() if k in PRAVDIVOSTNI_VYJIMKY and not h]:
                    del v[klic]
                if not v.get("otocit"):
                    v.pop("otocit", None)
                if int(v.get("otocit", 0)) != puvodni_otoceni:
                    # Souřadnice retuše se vztahují k otočenému listu; po otočení (a dělení
                    # dvoustrany) by neseděly a inpaint by zasáhl jiné místo, proto se ruší.
                    v.pop("retus", None)
                    v.pop("rohy", None)  # rohy platí pro snímek v dané orientaci
                # staré miniatury jiných orientací už nejsou potřeba
                aktualni_otoceni = int(v.get("otocit", 0))
                for klic in [k for k in self.miniatury
                             if k[0] == s["id"] and k[1] != aktualni_otoceni]:
                    del self.miniatury[klic]

    # --- retuš ---
    def _tahy_listu(self, s: dict, cislo_listu: int) -> list:
        return s["vyjimky"].setdefault("retus", {}).setdefault(str(cislo_listu), [])

    def pridej_tah(self, id_strany: int, cislo_listu: int, tah) -> None:
        self._zkontroluj_zmenu_seznamu()
        if not isinstance(tah, dict) or not isinstance(tah.get("body"), list) or not tah["body"]:
            raise ChybaPozadavku("Neplatný tah štětce.")
        body = []
        for bod in tah["body"][:MAX_BODU_V_TAHU]:
            if not (isinstance(bod, (list, tuple)) and len(bod) == 2):
                raise ChybaPozadavku("Neplatný bod tahu.")
            try:
                x, y = float(bod[0]), float(bod[1])
            except (TypeError, ValueError) as exc:
                raise ChybaPozadavku("Neplatný bod tahu.") from exc
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ChybaPozadavku("Neplatný bod tahu.")
            body.append([max(0.0, min(1.0, x)), max(0.0, min(1.0, y))])
        r = _cislo(tah, "r", 0.01, 0.002, 0.08)
        with self.zamek:
            tahy = self._tahy_listu(self._strana(id_strany), _cislo_listu(cislo_listu))
            if len(tahy) >= MAX_TAHU_NA_LIST:
                raise ChybaPozadavku("Příliš mnoho tahů retuše na jednom listu.", 413)
            tahy.append({"r": r, "body": body})

    def zpet_tah(self, id_strany: int, cislo_listu: int) -> None:
        self._zkontroluj_zmenu_seznamu()  # během exportu se výjimky neupravují
        with self.zamek:
            tahy = self._tahy_listu(self._strana(id_strany), _cislo_listu(cislo_listu))
            if tahy:
                tahy.pop()

    def smaz_retus(self, id_strany: int, cislo_listu: int) -> None:
        self._zkontroluj_zmenu_seznamu()
        with self.zamek:
            self._tahy_listu(self._strana(id_strany), _cislo_listu(cislo_listu)).clear()

    # --- náhled a miniatury ---
    def nahled(self, d: dict) -> dict:
        with self.zamek:
            s = copy.deepcopy(self._strana(self.int_id(d.get("id"))))
        cislo_listu = _cislo_listu(d.get("list", 0))

        nastaveni = sestav_nastaveni(d)
        vyjimka = s["vyjimky"]
        dpi = nastaveni["dpi"]

        try:
            with self.nahledy:
                # Stejné načtení, stejné DPI i stejný řetězec kroků jako při exportu
                img = fr.nacti_polozku(s["typ"], str(s["cesta"]), s["idx"], dpi)
                if d.get("syrove"):
                    # původní (jen otočený) snímek pro ruční výběr rohů listu
                    surovy = fr.otoc_obrazek(img, vyjimka.get("otocit", 0))
                    zmenseni = min(1.0, 1800.0 / max(surovy.shape[:2]))
                    if zmenseni < 1.0:
                        surovy = fr.cv2.resize(surovy, None, fx=zmenseni, fy=zmenseni,
                                               interpolation=fr.cv2.INTER_AREA)
                    return {"pred": jpeg_base64(surovy), "rohy": vyjimka.get("rohy") or []}
                listy = fr.priprav_listy(
                    img,
                    rozdelovat=nastaveni["rozdelit"] and not vyjimka.get("nedelit"),
                    orez_okraju=nastaveni["orez"],
                    otocit=vyjimka.get("otocit", 0),
                    narovnat=nastaveni["narovnat"] and not vyjimka.get("original"),
                    rohy=vyjimka.get("rohy"),
                )
                cislo_listu = max(0, min(len(listy) - 1, cislo_listu))
                pred = listy[cislo_listu][1]
                po, statistiky = fr.zpracuj_list(
                    pred, fr.dpi_pro_cisteni(s["typ"], dpi), nastaveni["parametry"],
                    vyjimka, cislo_listu,
                )
        except (ValueError, OSError) as exc:
            raise ChybaPozadavku(self.ocisti_text(str(exc)), 422) from exc

        return {
            "pred": jpeg_base64(pred),
            "po": jpeg_base64(po),
            "pocet_listu": len(listy),
            "list": cislo_listu,
            "original": bool(vyjimka.get("original")),
            "puvodni_ilustrace": bool(vyjimka.get("puvodni_ilustrace")),
            "retus": len((vyjimka.get("retus") or {}).get(str(cislo_listu), [])),
            "statistiky": {k: float(v) for k, v in (statistiky or {}).items()},
            "dpi_odhad": s["typ"] != "pdf",  # u obrázků se DPI odhaduje z rozměrů
        }

    def miniatura(self, id_strany: int) -> bytes:
        with self.zamek:
            s = copy.deepcopy(self._strana(id_strany))
            klic = (id_strany, int(s["vyjimky"].get("otocit", 0)))
            if klic in self.miniatury:
                return self.miniatury[klic]
        try:
            with self.miniatury_sem:
                img = fr.nacti_miniaturu(s["typ"], str(s["cesta"]), s["idx"], max_strana=340)
                img = fr.otoc_obrazek(img, klic[1])
                uspech, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
                if not uspech:
                    raise RuntimeError("Miniaturu se nepodařilo zakódovat.")
        except (ValueError, OSError, RuntimeError) as exc:
            raise ChybaPozadavku(self.ocisti_text(str(exc)), 422) from exc
        data = buf.tobytes()
        with self.zamek:
            aktualni = next((x for x in self.strany if x["id"] == id_strany), None)
            # zastaralou miniaturu (stránka mezitím smazána nebo otočena) neukládat
            if aktualni is not None and int(aktualni["vyjimky"].get("otocit", 0)) == klic[1]:
                self.miniatury[klic] = data
                while len(self.miniatury) > MAX_MINIATUR:
                    del self.miniatury[next(iter(self.miniatury))]
        return data

    # --- předvolby ---
    def _nacti_presety(self) -> dict:
        for cesta in (soubor_presetu(), PRESETY_PUVODNI_UMISTENI):
            try:
                if cesta.is_symlink():
                    continue
                data = json.loads(cesta.read_text(encoding="utf-8"))
                presety = data.get("presety", {}) if isinstance(data, dict) else {}
                if not isinstance(presety, dict):
                    continue
                return {
                    _text(n, 60): sanitizuj_preset(h)
                    for n, h in presety.items()
                    if isinstance(h, dict) and _text(n, 60)
                }
            except (OSError, ValueError, AttributeError):  # nosec B112 - poškozený soubor přeskočit
                continue
        return {}

    def _zapis_presety(self, presety: dict):
        cesta = soubor_presetu()
        tmp = cesta.with_suffix(".json.tmp")
        if cesta.is_symlink() or tmp.is_symlink():
            raise ChybaPozadavku(
                "Soubor s předvolbami je symbolický odkaz, ukládání odmítnuto.", 500)
        try:
            cesta.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps({"verze": 1, "presety": presety}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, cesta)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise ChybaPozadavku(
                f"Předvolbu se nepodařilo uložit do {cesta}: {exc.strerror or exc}", 500
            ) from exc

    def presety(self) -> dict:
        with self.presety_zamek:
            return {"vestavene": VESTAVENE_PRESETY, "vlastni": self._nacti_presety()}

    def uloz_preset(self, nazev, hodnoty) -> dict:
        nazev = _text(nazev, 60)
        if not nazev or not isinstance(hodnoty, dict):
            raise ChybaPozadavku("Zadejte název předvolby.")
        if nazev in VESTAVENE_PRESETY:
            raise ChybaPozadavku("Název patří vestavěné předvolbě, zvolte jiný.")
        with self.presety_zamek:
            vlastni = self._nacti_presety()
            if nazev not in vlastni and len(vlastni) >= MAX_PRESETU:
                raise ChybaPozadavku(f"Lze uložit nejvýše {MAX_PRESETU} vlastních předvoleb.")
            vlastni[nazev] = sanitizuj_preset(hodnoty)
            self._zapis_presety(vlastni)
        return self.presety()

    def smaz_preset(self, nazev) -> dict:
        with self.presety_zamek:
            vlastni = self._nacti_presety()
            if vlastni.pop(_text(nazev, 60), None) is not None:
                self._zapis_presety(vlastni)
        return self.presety()

    # --- export ---
    def spust_export(self, d: dict):
        nastaveni = sestav_nastaveni(d)

        jazyky = d.get("ocr") or []
        ocr = None
        if jazyky:
            if not self.ocr["dostupne"]:
                raise ChybaPozadavku("Tesseract OCR není nainstalovaný.")
            if (not isinstance(jazyky, list)
                    or any(not isinstance(j, str) or j not in self.ocr["jazyky"] for j in jazyky)):
                raise ChybaPozadavku("Neplatný jazyk OCR.")
            ocr = "+".join(jazyky)

        volne = shutil.disk_usage(self.pracovni).free  # I/O mimo zámek
        with self.zamek:
            if self.export_bezi():
                raise ChybaPozadavku("Export už běží.", 409)
            if self.zlom_bezi():
                raise ChybaPozadavku(
                    "Probíhá generování knihařského zlomu, počkejte na jeho konec.", 409)
            if not self.strany:
                raise ChybaPozadavku("Nejprve přidejte PDF nebo obrázky.")
            vstup_bajtu = sum(f["velikost"] for f in self.soubory)
            potreba = REZERVA_MISTA // 4 + vstup_bajtu // 2
            if volne < potreba:
                raise ChybaPozadavku("Na disku není dost místa pro výsledek exportu.", 507)

            polozky = [(s["typ"], str(s["cesta"]), s["idx"]) for s in self.strany]
            vyjimky = [copy.deepcopy(s["vyjimky"]) for s in self.strany]

            if self.export is not None:
                # Na Windows nelze smazat soubor, který se právě stahuje; zůstane do ukončení.
                with contextlib.suppress(OSError):
                    self.export.vystup.unlink(missing_ok=True)
            job = ExportJob(self.pracovni / "vystup" / f"export_{secrets.token_hex(6)}.pdf")
            self.export = job
            self.listky.clear()

        cpu = os.cpu_count() or 2
        jadra = cpu if cpu <= 2 else cpu - 1  # jedno jádro nechat prohlížeči

        def prubeh(aktualni: int, celkem: int, zprava: str):
            if job.zrusit.is_set():
                return  # nepřepisovat hlášku "Ruším..."
            zbyva = None
            if 2 <= aktualni < celkem:
                zbyva = int((time.monotonic() - job.start) / aktualni * (celkem - aktualni))
            job.nastav_pokud_bezi(aktualni=aktualni, celkem=celkem, zprava=zprava, zbyva_s=zbyva)

        def pracuj():
            try:
                vysledek = fr.zpracuj_vstupy_do_pdf_paralelne(
                    vstupni_cesty=[],
                    polozky=polozky,
                    vyjimky=vyjimky,
                    vystupni_pdf=str(job.vystup),
                    dpi=nastaveni["dpi"],
                    pocet_jader=jadra,
                    kvalita_jpeg=nastaveni["kvalita"],
                    rozdelovat_dvoustrany=nastaveni["rozdelit"],
                    parametry_cisteni=nastaveni["parametry"],
                    orez_okraju=nastaveni["orez"],
                    narovnat_foto=nastaveni["narovnat"],
                    sjednotit_format=nastaveni["sjednotit"],
                    metadata=nastaveni["metadata"],
                    ocr_jazyky=ocr,
                    prubeh=prubeh,
                    zrusit=job.zrusit,
                )
                job.nastav(
                    varovani=[self.ocisti_text(v) for v in vysledek["varovani"]],
                    pocet_stran=vysledek["stran"],
                    zbyva_s=None,
                    zprava="Hotovo.",
                    stav="hotovo",  # nakonec, a vše naráz
                )
            except InterruptedError:
                job.nastav(zprava="Export byl zrušen.", stav="zruseno")
            except Exception as exc:  # noqa: BLE001 - chyba se předá uživateli
                traceback.print_exc()
                job.nastav(chyba=self.ocisti_text(str(exc)), stav="chyba")

        threading.Thread(target=pracuj, name="export", daemon=True).start()

    def vytvor_listek(self, job: ExportJob | None = None) -> str:
        """Jednorázový krátkodobý lístek ke stažení PDF (token se tak nedostane do URL)."""
        with self.zamek:
            job = job if job is not None else self.export
            if job is None or job.stav != "hotovo" or not job.vystup.is_file():
                raise ChybaPozadavku("Výsledné PDF zatím není k dispozici.", 404)
            nyni = time.monotonic()
            self.listky = {k: v for k, v in self.listky.items() if v[0] > nyni}
            if len(self.listky) >= 100:
                raise ChybaPozadavku("Příliš mnoho aktivních odkazů ke stažení.", 429)
            listek = secrets.token_urlsafe(24)
            self.listky[listek] = (nyni + PLATNOST_LISTKU_S, job)
            return listek

    def spotrebuj_listek(self, listek: str) -> ExportJob | None:
        with self.zamek:
            zaznam = self.listky.pop(listek, None)
        if zaznam is None or zaznam[0] < time.monotonic():
            return None
        return zaznam[1]

    # --- knihařský zlom ---
    def zlom_bezi(self) -> bool:
        with self.zamek:
            job = self.zlom_job
        return job is not None and job.stav == "bezi"

    def zlom_stav(self) -> dict:
        with self.zamek:
            exp = self.export
            export_ok = bool(exp and exp.stav == "hotovo" and exp.vystup.is_file())
            vl = self.zlom_vstup
            return {
                "export": {"dostupne": export_ok, "stran": exp.pocet_stran if export_ok else 0},
                "vlastni": {"nazev": vl["nazev"], "stran": vl["stran"]} if vl else None,
                "nahranychStran": len(self.strany),
                "job": self.zlom_job.jako_dict() if self.zlom_job else None,
            }

    def _zlom_zdroj(self, ns: dict) -> tuple[Path, int, str]:
        with self.zamek:
            if ns["zdroj"] == "vlastni":
                vl = self.zlom_vstup
                if vl is None or not vl["cesta"].is_file():
                    raise ChybaPozadavku("Nejprve nahrajte vlastní PDF.", 409)
                return vl["cesta"], vl["stran"], vl["nazev"]
            exp = self.export
            if exp is not None and exp.stav == "hotovo" and exp.vystup.is_file():
                return exp.vystup, exp.pocet_stran, "kniha"
        raise ChybaPozadavku(
            "Vyčištěné PDF zatím neexistuje. Exportujte ho na kartě Čištění, "
            "nebo zvolte vlastní PDF.", 409)

    def zlom_nahraj(self, nazev: str, rfile, delka: int) -> dict:
        if self.zlom_bezi():
            raise ChybaPozadavku("Během generování zlomu nelze měnit zdroj.", 409)
        if delka == 0:
            raise ChybaPozadavku("Soubor je prázdný (0 B) nebo chybí hlavička Content-Length.", 400)
        if delka < 0 or delka > MAX_VELIKOST_ZLOM_VSTUPU:
            raise ChybaPozadavku("Neplatná velikost souboru (maximum je 4 GB).", 413)
        with self.zamek:
            volne = shutil.disk_usage(self.pracovni).free
            if volne - self.rezervovano - delka < REZERVA_MISTA:
                raise ChybaPozadavku("Na disku není dost volného místa pro nahrání PDF.", 507)
            self.rezervovano += delka
            id_souboru = secrets.token_hex(6)
        try:
            nazev = bezpecny_nazev(nazev)
            if not nazev.lower().endswith(".pdf"):
                nazev += ".pdf"
            cesta = self.pracovni / "zlom" / f"vstup_{id_souboru}.pdf"
            zbyva = delka
            try:
                with open(cesta, "wb") as f:
                    while zbyva > 0:
                        blok = rfile.read(min(1024 * 1024, zbyva))
                        if not blok:
                            raise ConnectionError("Přenos souboru byl přerušen.")
                        f.write(blok)
                        zbyva -= len(blok)
            except BaseException:  # úklid neúplného souboru; vždy se znovu vyhodí
                cesta.unlink(missing_ok=True)
                raise
            try:
                stran = imposition.zkontroluj_pdf(cesta)
            except (ValueError, OSError, RuntimeError) as exc:
                cesta.unlink(missing_ok=True)
                raise ChybaPozadavku(f"{nazev}: {self.ocisti_text(str(exc))}", 422) from exc
            with self.zamek:
                stare = self.zlom_vstup
                self.zlom_vstup = {"cesta": cesta, "nazev": nazev, "stran": stran}
            if stare is not None:
                stare["cesta"].unlink(missing_ok=True)
        finally:
            with self.zamek:
                self.rezervovano -= delka
        return self.zlom_stav()

    def zlom_smaz_vstup(self) -> dict:
        if self.zlom_bezi():
            raise ChybaPozadavku("Během generování zlomu nelze měnit zdroj.", 409)
        with self.zamek:
            stare, self.zlom_vstup = self.zlom_vstup, None
        if stare is not None:
            stare["cesta"].unlink(missing_ok=True)
        return self.zlom_stav()

    def _rozmer_prvni(self, cesta: Path) -> tuple[float, float] | None:
        try:
            st = cesta.stat()
        except OSError:
            return None
        klic = (str(cesta), st.st_mtime_ns, st.st_size)
        with self.zamek:
            if klic in self.zlom_rozmery:
                return self.zlom_rozmery[klic]
        rozmer = imposition.rozmer_prvni_stranky(cesta)
        with self.zamek:
            self.zlom_rozmery = {klic: rozmer}  # stačí poslední
        return rozmer

    def zlom_info(self, d: dict) -> dict:
        ns = imposition.sanitizuj_nastaveni(d)
        try:
            cesta, stran, _nazev = self._zlom_zdroj(ns)
            odhad = False
        except ChybaPozadavku:
            cesta, odhad = None, True
            with self.zamek:
                stran = len(self.strany)
        rozmer = self._rozmer_prvni(cesta) if cesta is not None else None
        try:
            info = imposition.spocitej_info(stran, ns, rozmer)
        except ValueError as exc:
            raise ChybaPozadavku(self.ocisti_text(str(exc)), 422) from exc
        info["zdroj"] = {"ok": not odhad, "stran": stran, "odhad": odhad}
        return info

    def zlom_nahled(self, d: dict) -> dict:
        ns = imposition.sanitizuj_nastaveni(d)
        cesta, stran, _nazev = self._zlom_zdroj(ns)
        try:
            info = imposition.spocitej_info(stran, ns)
            archy, var = imposition.vyber_archu_pro_nahled(
                ns, info["signatureInfo"]["total_sheets"])
            with self.zlom_nahledy:
                obrazky = imposition.nahled_archu(cesta, ns, archy)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ChybaPozadavku(self.ocisti_text(str(exc)), 422) from exc
        return {
            "obrazky": obrazky,
            "vybraneArchy": [i + 1 for i in archy],
            "signatureInfo": info["signatureInfo"],
            "varovani": info["varovani"] + var,
        }

    def zlom_spust(self, d: dict, zkusebni: bool = False):
        ns = imposition.sanitizuj_nastaveni(d)
        cesta, _stran, nazev_zdroje = self._zlom_zdroj(ns)
        vychozi_zaklad = Path(nazev_zdroje).stem if ns["zdroj"] == "vlastni" else "kniha"
        zaklad = bezpecny_nazev(vychozi_zaklad, 60)
        with self.zamek:
            if self.export_bezi():
                raise ChybaPozadavku("Běží export na kartě Čištění, počkejte na jeho konec.", 409)
            if self.zlom_bezi():
                raise ChybaPozadavku("Generování zlomu už běží.", 409)
            try:
                velikost = cesta.stat().st_size
            except OSError as exc:
                raise ChybaPozadavku("Zdrojové PDF už není k dispozici.", 404) from exc
            if shutil.disk_usage(self.pracovni).free < REZERVA_MISTA // 4 + 2 * velikost:
                raise ChybaPozadavku("Na disku není dost místa pro výsledek zlomu.", 507)
            stare = self.zlom_job
            adresar = self.pracovni / f"zlom_{secrets.token_hex(6)}"
            adresar.mkdir()
            job = ExportJob(adresar / "vystup.pdf")
            job.nazev_vychozi = f"{zaklad}_zlom.pdf"
            self.zlom_job = job
            self.listky = {k: v for k, v in self.listky.items() if v[1] is not stare}
        if stare is not None:  # výsledek předchozího zlomu už není potřeba
            with contextlib.suppress(OSError):
                shutil.rmtree(stare.vystup.parent, ignore_errors=True)

        def prubeh(aktualni: int, celkem: int, zprava: str):
            if job.zrusit.is_set():
                return
            zbyva = None
            if 2 <= aktualni < celkem:
                zbyva = int((time.monotonic() - job.start) / aktualni * (celkem - aktualni))
            job.nastav_pokud_bezi(aktualni=aktualni, celkem=celkem, zprava=zprava, zbyva_s=zbyva)

        def pracuj():
            try:
                job.nastav_pokud_bezi(zprava="Skládám archy…")
                vysledek = imposition.generuj(
                    cesta, ns, adresar, zaklad, archy=[0] if zkusebni else None,
                    prubeh=prubeh, zrusit=job.zrusit)
                konecny = self._zlom_zabal(vysledek, ns, adresar, zaklad, zkusebni)
                job.nastav(
                    vystup=konecny,
                    nazev_vychozi=konecny.name,
                    varovani=[self.ocisti_text(v) for v in vysledek["varovani"]],
                    pocet_stran=vysledek["plan"].celkem_stran,
                    zbyva_s=None, zprava="Hotovo.", stav="hotovo")
            except InterruptedError:
                job.nastav(zprava="Generování bylo zrušeno.", stav="zruseno")
            except (ValueError, OSError, RuntimeError) as exc:
                job.nastav(chyba=self.ocisti_text(str(exc)), stav="chyba")
            except Exception as exc:  # noqa: BLE001 - chyba se předá uživateli
                traceback.print_exc()
                job.nastav(chyba=self.ocisti_text(str(exc)), stav="chyba")
            finally:  # dílčí soubory, které nejsou výsledkem, se uklidí vždy
                with contextlib.suppress(OSError):
                    vysledny = job.vystup if job.stav == "hotovo" else None
                    for f in adresar.iterdir():
                        if f != vysledny:
                            f.unlink(missing_ok=True)

        threading.Thread(target=pracuj, name="zlom", daemon=True).start()

    @staticmethod
    def _zlom_zabal(vysledek: dict, ns: dict, adresar: Path, zaklad: str, zkusebni: bool) -> Path:
        agregat, slozky = vysledek["agregat"], vysledek["slozky"]
        if zkusebni:
            cil = adresar / f"{zaklad}_zkusebni_arch.pdf"
            agregat.replace(cil)
            return cil
        rezim = ns["rezimVystupu"]
        if rezim == "aggregated" and agregat is not None:
            return agregat
        if len(slozky) == 1 and rezim == "signatures":
            return slozky[0]
        if len(slozky) <= 1 and agregat is not None:
            return agregat
        cil = adresar / f"{zaklad}_zlom.zip"
        with zipfile.ZipFile(cil, "w", compression=zipfile.ZIP_STORED) as zf:
            if rezim == "both" and agregat is not None:
                zf.write(agregat, agregat.name)
            for s in slozky:
                zf.write(s, s.name)
        return cil

    def zlom_status(self) -> dict:
        with self.zamek:
            job = self.zlom_job
        return job.jako_dict() if job else {"stav": "zadny"}

    # předvolby zlomu
    def _nacti_presety_zlomu(self) -> dict:
        cesta = adresar_nastaveni() / "zlom_presety.json"
        try:
            if cesta.is_symlink():
                return {}
            data = json.loads(cesta.read_text(encoding="utf-8"))
            presety = data.get("presety", {}) if isinstance(data, dict) else {}
            if not isinstance(presety, dict):
                return {}
            return {
                _text(n, 60): imposition.sanitizuj_predvolbu_zlomu(h)
                for n, h in presety.items() if isinstance(h, dict) and _text(n, 60)
            }
        except (OSError, ValueError, AttributeError):
            return {}

    def _zapis_presety_zlomu(self, presety: dict):
        cesta = adresar_nastaveni() / "zlom_presety.json"
        tmp = cesta.with_suffix(".json.tmp")
        if cesta.is_symlink() or tmp.is_symlink():
            raise ChybaPozadavku(
                "Soubor s předvolbami je symbolický odkaz, ukládání odmítnuto.", 500)
        try:
            cesta.parent.mkdir(parents=True, exist_ok=True)
            obsah = json.dumps({"verze": 1, "presety": presety}, ensure_ascii=False, indent=2)
            tmp.write_text(obsah, encoding="utf-8")
            os.replace(tmp, cesta)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            raise ChybaPozadavku(
                f"Předvolbu se nepodařilo uložit do {cesta}: {exc.strerror or exc}", 500) from exc

    def presety_zlomu(self) -> dict:
        with self.presety_zamek:
            return {
                "vestavene": {n: imposition.sanitizuj_predvolbu_zlomu(h)
                              for n, h in imposition.VESTAVENE_PRESETY_ZLOMU.items()},
                "vlastni": self._nacti_presety_zlomu(),
            }

    def uloz_preset_zlomu(self, nazev, hodnoty) -> dict:
        nazev = _text(nazev, 60)
        if not nazev or not isinstance(hodnoty, dict):
            raise ChybaPozadavku("Zadejte název předvolby.")
        if nazev in imposition.VESTAVENE_PRESETY_ZLOMU:
            raise ChybaPozadavku("Název patří vestavěné předvolbě, zvolte jiný.")
        with self.presety_zamek:
            vlastni = self._nacti_presety_zlomu()
            if nazev not in vlastni and len(vlastni) >= MAX_PRESETU:
                raise ChybaPozadavku(f"Lze uložit nejvýše {MAX_PRESETU} vlastních předvoleb.")
            vlastni[nazev] = imposition.sanitizuj_predvolbu_zlomu(hodnoty)
            self._zapis_presety_zlomu(vlastni)
        return self.presety_zlomu()

    def smaz_preset_zlomu(self, nazev) -> dict:
        with self.presety_zamek:
            vlastni = self._nacti_presety_zlomu()
            if vlastni.pop(_text(nazev, 60), None) is not None:
                self._zapis_presety_zlomu(vlastni)
        return self.presety_zlomu()

    # --- ukončení ---
    def zastav(self):
        if self.server is not None:
            threading.Thread(target=self.server.shutdown, daemon=True).start()

    def uklid(self):
        if self._uklizeno:
            return
        self._uklizeno = True
        if self.export is not None:
            self.export.zrusit.set()
        shutil.rmtree(self.pracovni, ignore_errors=True)


def uklid_osirele_slozky(max_stari_s: float = STARE_SLOZKY_S) -> int:
    """Smaže zbytky po předchozích relacích ukončených násilně (zavřením konzole)."""
    zaklad = Path(tempfile.gettempdir())
    nyni = time.time()
    smazano = 0
    for p in zaklad.glob("foliorestorer_*"):
        try:
            if p.is_symlink() or not p.is_dir():
                continue
            znacka = p / ".alive"
            stari = znacka.stat().st_mtime if znacka.exists() else p.stat().st_mtime
            if nyni - stari > max_stari_s:
                shutil.rmtree(p, ignore_errors=True)
                smazano += 1
        except OSError:  # nosec B112 - nedostupnou složku přeskočit
            continue
    return smazano


def hlidac_prohlizece(app: Aplikace, limit: float):
    """Ukončí server, když se prohlížeč dlouho neozve (okno bylo zavřeno)."""
    posledni_tik = time.monotonic()
    while True:
        time.sleep(5)
        nyni = time.monotonic()
        if nyni - posledni_tik > 60:
            # Počítač byl uspán (smyčka měla běžet po 5 s): prohlížeč se po probuzení
            # musí stihnout znovu ozvat, proto se odpočet bez pingu začne od nuly.
            app.zaznamenej_ping()
        posledni_tik = nyni
        app.dotkni()
        ticho = app.sekundy_od_pingu()
        if ticho is not None and ticho > limit and not app.export_bezi() and not app.zlom_bezi():
            print("Prohlížeč se dlouho neozval, ukončuji program.")
            app.zastav()
            return


# ------------------------------------------------------------------------------
# HTTP vrstva
# ------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    app: Aplikace  # nastaví main()
    server_version = "FolioRestorer"
    timeout = 1800  # velké soubory na pomalém disku; 5 minut by spojení přerušilo

    def log_message(self, format, *args):  # noqa: A002
        pass  # nosec B110  # ticho; chyby se vypisují samostatně

    # --- zabezpečení ---
    def _over_host(self):
        host = (self.headers.get("Host") or "").lower()
        povolene = {f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}"}
        if host not in povolene:
            raise ChybaPozadavku("Neplatná hlavička Host.", 403)
        origin = (self.headers.get("Origin") or "").lower()
        if origin and origin not in {f"http://{h}" for h in povolene}:
            raise ChybaPozadavku("Neplatná hlavička Origin.", 403)

    def _over_token(self):
        # Token se přijímá výhradně v hlavičce (nikdy v URL: ta končí v historii prohlížeče)
        token = self.headers.get("X-Folio-Token") or ""
        if not secrets.compare_digest(token, self.app.token):
            raise ChybaPozadavku("Chybí nebo je neplatný přístupový token.", 403)

    def _hlavicky_zabezpeceni(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", HLAVICKA_CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")  # izolace okna (tabnabbing)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Cache-Control", "no-store")

    # --- odpovědi ---
    def _posli(self, kod: int, telo: bytes, typ: str):
        self.send_response(kod)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(telo)))
        self._hlavicky_zabezpeceni()
        self.end_headers()
        self.wfile.write(telo)

    def _json(self, obj, kod: int = 200):
        telo = json.dumps(obj, ensure_ascii=False, default=float).encode("utf-8")
        self._posli(kod, telo, "application/json; charset=utf-8")

    def _chyba(self, kod: int, zprava: str):
        self.close_connection = True
        try:
            self._json({"chyba": self.app.ocisti_text(zprava)}, kod)
        except (BrokenPipeError, ConnectionError):  # nosec B110
            pass

    def _zahod_telo(self, delka: int):
        """Přečte a zahodí tělo požadavku (jen rozumně velké)."""
        zbyva = delka if 0 < delka <= MAX_ZAHOZENI_TELA else 0
        while zbyva > 0:
            blok = self.rfile.read(min(1024 * 1024, zbyva))
            if not blok:
                break
            zbyva -= len(blok)

    def _cti_json(self) -> dict:
        try:
            delka = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ChybaPozadavku("Neplatný Content-Length.") from exc
        if delka < 0:
            raise ChybaPozadavku("Neplatný Content-Length.")
        if delka > MAX_VELIKOST_JSON:
            raise ChybaPozadavku("Požadavek je příliš velký.", 413)
        if delka == 0:
            return {}
        typ = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if typ != "application/json":
            raise ChybaPozadavku("Očekáván Content-Type application/json.", 415)
        try:
            data = json.loads(self.rfile.read(delka).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ChybaPozadavku("Neplatný JSON.") from exc
        if not isinstance(data, dict):
            raise ChybaPozadavku("Očekáván JSON objekt.")
        return data

    def _over_puvod_pozadavku(self):
        """Další vrstva ochrany proti CSRF: prohlížeč u požadavků z cizích webů posílá
        Sec-Fetch-Site: cross-site (či same-site); API přijímá jen vlastní stránku."""
        puvod = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if puvod and puvod not in ("same-origin", "none"):
            raise ChybaPozadavku("Požadavek z jiného webu byl odmítnut.", 403)

    # --- směrování ---
    def _obsluz(self, metoda: str):
        try:
            self._over_host()
            url = urlparse(self.path)
            dotaz = parse_qs(url.query)
            cesta = url.path
            if cesta.startswith("/api/"):
                self._over_puvod_pozadavku()
            if metoda == "GET" and not cesta.startswith("/api/"):
                return self._staticky(cesta)
            if not cesta.startswith("/api/"):
                raise ChybaPozadavku("Nenalezeno.", 404)
            if metoda == "GET" and cesta == "/api/export/download":
                return self._stahni(dotaz)  # autorizuje se jednorázovým lístkem
            self._over_token()
            self._api(metoda, cesta, dotaz)
        except ChybaPozadavku as exc:
            self._chyba(exc.kod, str(exc))
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._chyba(500, f"Chyba serveru: {exc}")

    def do_GET(self):  # noqa: N802
        self._obsluz("GET")

    def do_POST(self):  # noqa: N802
        self._obsluz("POST")

    def _staticky(self, cesta: str):
        if cesta == "/":
            html = (STATICKE / "index.html").read_text(encoding="utf-8")
            html = html.replace("__TOKEN__", html_mod.escape(self.app.token, quote=True))
            return self._posli(200, html.encode("utf-8"), MIME[".html"])
        if not cesta.startswith("/static/"):
            raise ChybaPozadavku("Nenalezeno.", 404)
        soubor = (STATICKE / cesta[len("/static/"):]).resolve()
        if STATICKE.resolve() not in soubor.parents or not soubor.is_file():
            raise ChybaPozadavku("Nenalezeno.", 404)
        typ = (MIME.get(soubor.suffix.lower())
               or mimetypes.guess_type(soubor.name)[0]
               or "application/octet-stream")
        self._posli(200, soubor.read_bytes(), typ)

    def _api(self, metoda: str, cesta: str, dotaz: dict):
        if metoda == "GET":
            return self._api_get(cesta, dotaz)
        if cesta == "/api/upload":
            return self._api_upload(dotaz)
        if cesta == "/api/zlom/upload":
            return self._api_zlom_upload(dotaz)
        return self._api_post(cesta, self._cti_json())

    def _api_get(self, cesta: str, dotaz: dict):
        app = self.app
        if cesta == "/api/state":
            return self._json(app.stav())
        if cesta == "/api/ping":
            app.zaznamenej_ping()
            return self._json({"ok": True})
        if cesta == "/api/export/status":
            return self._json(app.stav_exportu())
        if cesta == "/api/presety":
            return self._json(app.presety())
        if cesta == "/api/zlom/state":
            return self._json(app.zlom_stav())
        if cesta == "/api/zlom/status":
            return self._json(app.zlom_status())
        if cesta == "/api/zlom/presety":
            return self._json(app.presety_zlomu())
        if cesta == "/api/thumb":
            try:
                id_strany = int((dotaz.get("id") or [""])[0])
            except ValueError as exc:
                raise ChybaPozadavku("Neplatné ID stránky.") from exc
            return self._posli(200, app.miniatura(id_strany), "image/jpeg")
        raise ChybaPozadavku("Nenalezeno.", 404)

    def _api_upload(self, dotaz: dict):
        app = self.app
        nazev = (dotaz.get("name") or ["soubor"])[0]
        try:
            delka = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ChybaPozadavku("Neplatný Content-Length.") from exc
        if delka < 0:
            raise ChybaPozadavku("Neplatný Content-Length.")
        if app.export_bezi():
            self._zahod_telo(delka)  # jinak by prohlížeč dostal jen přerušené spojení
            raise ChybaPozadavku("Během exportu nelze přidávat soubory.", 409)
        try:
            app.uloz_soubor(nazev, self.rfile, delka)
        except ChybaPozadavku as exc:
            if exc.kod in (413, 507):
                self._zahod_telo(delka)
            raise
        return self._json(app.stav())

    def _api_zlom_upload(self, dotaz: dict):
        app = self.app
        nazev = (dotaz.get("name") or ["zdroj.pdf"])[0]
        try:
            delka = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ChybaPozadavku("Neplatný Content-Length.") from exc
        if delka < 0:
            raise ChybaPozadavku("Neplatný Content-Length.")
        try:
            stav = app.zlom_nahraj(nazev, self.rfile, delka)
        except ChybaPozadavku as exc:
            if exc.kod in (409, 413, 507):
                self._zahod_telo(delka)  # jinak by prohlížeč dostal jen přerušené spojení
            raise
        return self._json(stav)

    def _api_retus(self, cesta: str, d: dict):
        app = self.app
        id_strany = app.int_id(d.get("id"))
        cislo_listu = _cislo_listu(d.get("list"))
        if cesta == "/api/retus":
            app.pridej_tah(id_strany, cislo_listu, d.get("tah"))
        elif cesta == "/api/retus/zpet":
            app.zpet_tah(id_strany, cislo_listu)
        else:
            app.smaz_retus(id_strany, cislo_listu)
        return self._json(app.stav())

    def _api_post(self, cesta: str, d: dict):
        app = self.app
        ids = d.get("ids") if isinstance(d.get("ids"), list) else []
        if cesta == "/api/clear":
            app.vymaz_vse()
        elif cesta == "/api/pages/delete":
            app.smaz_strany(ids)
        elif cesta == "/api/pages/reorder":
            app.zmen_poradi(d.get("poradi") if isinstance(d.get("poradi"), list) else [])
        elif cesta == "/api/pages/override":
            app.nastav_vyjimku(ids, d)
        elif cesta in ("/api/retus", "/api/retus/zpet", "/api/retus/smazat"):
            return self._api_retus(cesta, d)
        elif cesta == "/api/preview":
            return self._json(app.nahled(d))
        elif cesta == "/api/presety/uloz":
            return self._json(app.uloz_preset(d.get("nazev"), d.get("hodnoty")))
        elif cesta == "/api/presety/smazat":
            return self._json(app.smaz_preset(d.get("nazev")))
        elif cesta == "/api/export":
            app.spust_export(d)
            return self._json({"ok": True}, 202)
        elif cesta == "/api/export/listek":
            return self._json({"listek": app.vytvor_listek()})
        elif cesta == "/api/export/cancel":
            job = app.bezici_export()
            if job is not None:
                job.zrusit.set()
                job.nastav_pokud_bezi(zprava="Ruším... (dokončuji rozpracované strany)")
            return self._json({"ok": True})
        elif cesta == "/api/zlom/info":
            return self._json(app.zlom_info(d))
        elif cesta == "/api/zlom/preview":
            return self._json(app.zlom_nahled(d))
        elif cesta in ("/api/zlom/generate", "/api/zlom/test"):
            app.zlom_spust(d, zkusebni=cesta.endswith("/test"))
            return self._json({"ok": True}, 202)
        elif cesta == "/api/zlom/cancel":
            with app.zamek:
                job = app.zlom_job
            if job is not None and job.stav == "bezi":
                job.zrusit.set()
                job.nastav_pokud_bezi(zprava="Ruším…")
            return self._json({"ok": True})
        elif cesta == "/api/zlom/listek":
            with app.zamek:
                job = app.zlom_job
            return self._json({"listek": app.vytvor_listek(job)})
        elif cesta == "/api/zlom/zdroj/smazat":
            return self._json(app.zlom_smaz_vstup())
        elif cesta == "/api/zlom/presety/uloz":
            return self._json(app.uloz_preset_zlomu(d.get("nazev"), d.get("hodnoty")))
        elif cesta == "/api/zlom/presety/smazat":
            return self._json(app.smaz_preset_zlomu(d.get("nazev")))
        elif cesta == "/api/shutdown":
            self._json({"ok": True})
            app.zastav()
            return None
        else:
            raise ChybaPozadavku("Nenalezeno.", 404)
        return self._json(app.stav())

    def _stahni(self, dotaz: dict):
        job = self.app.spotrebuj_listek((dotaz.get("listek") or [""])[0])
        if job is None or job.stav != "hotovo":
            raise ChybaPozadavku("Odkaz ke stažení vypršel nebo už byl použit.", 403)
        pripona = job.vystup.suffix.lower()
        if pripona not in (".pdf", ".zip"):
            pripona = ".pdf"
        nazev = bezpecny_nazev((dotaz.get("jmeno") or [job.nazev_vychozi])[0])
        if not nazev.lower().endswith(pripona):
            zaklad_nazvu = Path(nazev).stem if nazev.lower().endswith((".pdf", ".zip")) else nazev
            nazev = zaklad_nazvu + pripona
        typ = "application/zip" if pripona == ".zip" else "application/pdf"
        with contextlib.ExitStack() as zasobnik:
            try:
                soubor = zasobnik.enter_context(open(job.vystup, "rb"))
            except OSError as exc:
                raise ChybaPozadavku("Výsledné PDF už není k dispozici.", 404) from exc
            self.send_response(200)
            self.send_header("Content-Type", typ)
            self.send_header("Content-Length", str(os.fstat(soubor.fileno()).st_size))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"vystup{pripona}\"; filename*=UTF-8''{quote(nazev)}",
            )
            self._hlavicky_zabezpeceni()
            self.end_headers()
            shutil.copyfileobj(soubor, self.wfile, 1024 * 1024)


# ------------------------------------------------------------------------------
# Spuštění
# ------------------------------------------------------------------------------
_ref_ctrl_handleru = None  # reference, aby ji neodklidil garbage collector


def nastav_ukonceni(app: Aplikace):
    """Uklidit dočasné soubory i při zavření okna konzole nebo signálu SIGTERM/SIGHUP."""
    atexit.register(app.uklid)

    def _ukonci(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    for nazev in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        cislo = getattr(signal, nazev, None)
        if cislo is not None:
            try:
                signal.signal(cislo, _ukonci)
            except (ValueError, OSError):  # nosec B110 - best effort
                pass

    if os.name == "nt":  # zavření křížkem v okně konzole nespustí blok finally
        global _ref_ctrl_handleru  # noqa: PLW0603
        try:
            import ctypes  # noqa: PLC0415 - jen na Windows

            typ_handleru = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

            def obsluha(typ_udalosti):
                if typ_udalosti in (2, 5, 6):  # CTRL_CLOSE / LOGOFF / SHUTDOWN
                    with contextlib.suppress(Exception):  # nesmí shodit handler konzole
                        app.uklid()
                return 0  # dál nechat zpracovat výchozím handlerem

            _ref_ctrl_handleru = typ_handleru(obsluha)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetConsoleCtrlHandler.argtypes = [typ_handleru, ctypes.c_bool]
            kernel32.SetConsoleCtrlHandler.restype = ctypes.c_bool
            kernel32.SetConsoleCtrlHandler(_ref_ctrl_handleru, True)
        except (ImportError, AttributeError, OSError, ValueError):  # nosec B110 - best effort
            pass


def vytvor_server(port: int) -> tuple[ThreadingHTTPServer, int]:
    for kandidat in range(port, port + 30):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", kandidat), Handler)
            server.daemon_threads = True
            return server, kandidat
        except OSError:  # nosec B112 - zkusit další port
            continue
    raise OSError(f"Nepodařilo se najít volný port v rozsahu {port}-{port + 29}.")


def main():
    for proud in (sys.stdout, sys.stderr):
        try:
            proud.reconfigure(errors="replace")  # starší konzole bez Unicode
        except (AttributeError, ValueError):  # nosec B110 - starší konzole bez reconfigure
            pass

    parser = argparse.ArgumentParser(description="FolioRestorer - lokální webové rozhraní")
    parser.add_argument("--port", type=int, default=8765, help="počáteční port (výchozí 8765)")
    parser.add_argument(
        "--bez-prohlizece", action="store_true", help="neotevírat prohlížeč automaticky")
    parser.add_argument("--limit", type=float, default=CASOVY_LIMIT_BEZ_PINGU,
                        help="po kolika sekundách bez odezvy prohlížeče se program ukončí")
    args = parser.parse_args()
    if not 1 <= args.port <= 65505:
        parser.error("Port musí být v rozsahu 1 až 65505.")
    if not math.isfinite(args.limit) or args.limit < 10:
        parser.error("Limit neaktivity musí být alespoň 10 sekund.")

    smazano = uklid_osirele_slozky()
    if smazano:
        print(f"Uklizeno {smazano} osiřelých dočasných složek z dřívějších relací.")

    server, port = vytvor_server(args.port)
    app = Aplikace(port)
    app.server = server
    Handler.app = app
    nastav_ukonceni(app)

    url = f"http://127.0.0.1:{port}/"
    print("=" * 64)
    print(f" FolioRestorer {fr.VERZE} běží na adrese:", url)
    print(" Okno prohlížeče se otevře samo. Program ukončíte tlačítkem")
    print(" 'Ukončit program' v prohlížeči nebo zavřením tohoto okna (Ctrl+C).")
    if app.ocr["dostupne"]:
        print(" OCR: Tesseract nalezen, jazyky:", ", ".join(app.ocr["jazyky"]))
    print("=" * 64)

    threading.Thread(target=hlidac_prohlizece, args=(app, args.limit), daemon=True).start()
    if not args.bez_prohlizece:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nUkončuji...")
    finally:
        server.server_close()
        app.uklid()


if __name__ == "__main__":
    # "spawn" na všech systémech: spolehlivé vedle vícevláknového serveru
    multiprocessing.set_start_method("spawn", force=True)
    multiprocessing.freeze_support()
    main()
