import argparse
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import math
import multiprocessing
import os
from pathlib import Path
import re
import subprocess  # nosec B404 - spouští se jen Tesseract, bez shellu, viz _ocr_jedna_strana
import sys
import tempfile
import threading
import time
import warnings

import cv2
import pymupdf  # PyMuPDF; od verze 1.24.3 se importuje jako pymupdf (název fitz je zastaralý)
import img2pdf
import numpy as np
from PIL import Image, ImageOps

# Pillow ve výchozím stavu vyhazuje chybu u obrázků nad ~178 Mpx, ještě než je stihneme
# bezpečně zmenšit. Povolíme načtení do 250 Mpx; vlastní kontrola je v _nacti_obrazek_bezpecne.
Image.MAX_IMAGE_PIXELS = 250_000_000

# Bezpečnostní limit proti vyčerpání RAM (Decompression Bomb) při obřích stranách PDF
MIN_NADECH_PAPIRU = 6.0  # nejmenší barevný nádech papíru (a*, b*), při němž se papír uvnitř ilustrací čistí
MAX_ROZUMNA_DELKA_STRANY_PALCE = 30.0  # delší strana stránky PDF, nad kterou je rozměr nesmyslný
CILOVA_DELKA_NESMYSLNE_STRANY_PALCE = 12.0  # na tuto délku se taková strana přepočte
MAX_PIXELU_NA_STRANKU = 60_000_000  # cca 60 Mpx (~180 MB v RGB)
MIN_ROZMER_STRANKY_PX = 16
VERZE = "2.3"  # číslo verze programu (viz CHANGELOG.txt)

# Rozlišení textu a ilustrace v masce (hodnoty pro referenčních 250 DPI):
# komponenta širší / vyšší než tyto meze se v běžném textu nevyskytuje.
VELKA_KOMPONENTA_SIRKA_PX = 250
VELKA_KOMPONENTA_VYSKA_PX = 80
KONTRAST_TENKEHO_TAHU = 38.0  # tah tmavší o tolik než okolí je text, ne prosvítání
HUSTOTA_ILUSTRACE = 0.33  # podíl inkoustu v obdélníku, nad nímž jde vždy o ilustraci
MAX_PIXELU_NACTENI = 120_000_000  # tvrdý limit pro načtení obrázku (RAM)

PODPOROVANE_OBRAZKY = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}

# Všechny pixelové konstanty čisticího řetězce (velikosti jader, ochranné okraje,
# minimální plocha ilustrace...) jsou naladěny pro toto rozlišení a při jiném
# DPI se přepočítávají (viz meritko_podle_dpi).
REFERENCNI_DPI = 250.0
# U obrázků bez známého DPI se rozlišení odhadne z delší strany jednoho listu
# (typická kniha ~ 8,5 palce = 21,5 cm na výšku).
PREDPOKLADANA_DELKA_LISTU_PALCE = 8.5
MIN_MERITKO_DPI = 0.3
MAX_MERITKO_DPI = 3.0


def meritko_podle_dpi(dpi: float | None) -> float:
    """Poměr mezi skutečným a referenčním rozlišením (1.0 = referenční 250 DPI)."""
    if not dpi or dpi <= 0:
        return 1.0
    return max(MIN_MERITKO_DPI, min(MAX_MERITKO_DPI, float(dpi) / REFERENCNI_DPI))


def odhadni_dpi_z_rozmeru(img_bgr: np.ndarray) -> float:
    """Hrubý odhad DPI z velikosti obrázku, když rozlišení skenu neznáme."""
    delsi_strana = max(img_bgr.shape[:2])
    return max(72.0, min(600.0, delsi_strana / PREDPOKLADANA_DELKA_LISTU_PALCE))


def dpi_pro_cisteni(typ_zdroje: str, dpi_renderu: int) -> float | None:
    """DPI, které se předá čisticímu řetězci.

    U stránek PDF známe přesné DPI renderu. U obrázků je None, protože jejich
    rozlišení není spolehlivě známé (odhadne se z rozměrů až u konkrétního listu).
    """
    return float(dpi_renderu) if typ_zdroje == "pdf" else None


def _licha(hodnota: float, minimum: int = 3) -> int:
    """Zaokrouhlí na nejbližší liché celé číslo (požadavek OpenCV jader)."""
    n = max(minimum, int(round(hodnota)))
    return n if n % 2 == 1 else n + 1


# ==============================================================================
# 0. DETEKCE DVOUSTRAN A NALEZENÍ HŘBETU KNIHY
# ==============================================================================
def je_dvoustrana(img_bgr: np.ndarray, min_pomer_stran: float = 1.15) -> bool:
    """Určí na základě poměru stran, zda jde o dvoustránkový sken (na šířku)."""
    vyska, sirka = img_bgr.shape[:2]
    if vyska < MIN_ROZMER_STRANKY_PX or sirka < MIN_ROZMER_STRANKY_PX:
        return False
    return (sirka / float(vyska)) >= min_pomer_stran


def najdi_osu_hrbetu(
    img_bgr: np.ndarray, okno_hledani: tuple[float, float] = (0.38, 0.62)
) -> int:
    """Najde x-ovou souřadnici hřbetu knihy ve středové zóně dvoustrany."""
    vyska, sirka = img_bgr.shape[:2]

    meritko = min(1.0, 800.0 / max(sirka, 1))
    male_w = max(10, int(round(sirka * meritko)))
    male_h = max(10, int(round(vyska * meritko)))
    img_male = cv2.resize(
        img_bgr, (male_w, male_h), interpolation=cv2.INTER_AREA
    )

    l_ch = cv2.cvtColor(img_male, cv2.COLOR_BGR2LAB)[:, :, 0].astype(np.float32)

    y1, y2 = int(male_h * 0.12), int(male_h * 0.88)
    vyrez_l = l_ch[y1:y2, :]

    profil_jasu = np.mean(vyrez_l, axis=0)
    okno_vyhlazeni = max(3, int(male_w * 0.015) | 1)
    profil_jasu = cv2.GaussianBlur(
        profil_jasu.reshape(1, -1), (okno_vyhlazeni, 1), 0
    ).flatten()

    sobel_x = np.abs(cv2.Sobel(vyrez_l, cv2.CV_32F, 1, 0, ksize=3))
    profil_textu = np.mean(sobel_x, axis=0)
    profil_textu = cv2.GaussianBlur(
        profil_textu.reshape(1, -1), (okno_vyhlazeni, 1), 0
    ).flatten()

    def _norm(arr: np.ndarray) -> np.ndarray:
        mn, mx = float(np.min(arr)), float(np.max(arr))
        if mx - mn < 1e-5:
            return np.zeros_like(arr)
        return (arr - mn) / (mx - mn)

    norm_jas = _norm(profil_jasu)
    norm_text = _norm(profil_textu)

    x_pozice = np.linspace(0.0, 1.0, male_w)
    penalizace_stredu = np.abs(x_pozice - 0.5) * 0.4
    skore_hrbetu = (0.45 * norm_jas) + (0.45 * norm_text) + penalizace_stredu

    x_start = int(male_w * okno_hledani[0])
    x_end = max(x_start + 1, int(male_w * okno_hledani[1]))

    idx_min = x_start + int(np.argmin(skore_hrbetu[x_start:x_end]))
    x_hrbet_plne = int(round(idx_min / meritko))

    return max(1, min(sirka - 1, x_hrbet_plne))


def rozdel_dvoustranu(
    img_bgr: np.ndarray, prekryv_px: int = 8
) -> list[tuple[str, np.ndarray]]:
    """Pokud jde o dvoustranu, najde hřbet a rozdělí sken na levou a pravou stranu."""
    if not je_dvoustrana(img_bgr):
        return [("single", img_bgr)]

    x_hrbet = najdi_osu_hrbetu(img_bgr)
    sirka = img_bgr.shape[1]

    x_leva_konec = min(sirka, x_hrbet + prekryv_px)
    x_prava_start = max(0, x_hrbet - prekryv_px)

    leva_strana = img_bgr[:, :x_leva_konec].copy()
    prava_strana = img_bgr[:, x_prava_start:].copy()

    return [("left", leva_strana), ("right", prava_strana)]


# ==============================================================================
# 1. DETEKCE A OCHRANA ILUSTRACÍ / TABULEK
# ==============================================================================
def _vypada_jako_ilustrace(vyrez_bin: np.ndarray, meritko: float) -> bool:
    """Rozliší ilustraci/tabulku od úseku obyčejného textu slitého zavřením.

    Operace MORPH_CLOSE slévá sousední slova do bloků; úsek řádku o několika slovech
    pak může překročit minimální plochu a byl by omylem považován za ilustraci
    (zůstalo by v něm původní zažloutlé pozadí). Text se skládá jen z malých
    souvislých komponent (písmena, nejvýše slova), kdežto ilustrace, rytiny
    a tabulky obsahují dlouhé čáry nebo velké souvislé plochy. Velmi hustě
    zaplněné oblasti (rastr, tmavé plochy) se berou jako ilustrace vždy.
    """
    if vyrez_bin.size == 0:
        return False
    if float(np.mean(vyrez_bin > 0)) >= HUSTOTA_ILUSTRACE:
        return True
    pocet, _, statistiky, _ = cv2.connectedComponentsWithStats(vyrez_bin, connectivity=8)
    if pocet <= 1:
        return False
    komponenty = statistiky[1:]
    komponenty = komponenty[komponenty[:, cv2.CC_STAT_AREA] >= 6]  # bez drobného šumu
    if komponenty.size == 0:
        return False
    sirky = komponenty[:, cv2.CC_STAT_WIDTH]
    vysky = komponenty[:, cv2.CC_STAT_HEIGHT]
    return bool(
        np.any(sirky > VELKA_KOMPONENTA_SIRKA_PX * meritko)
        or np.any(vysky > VELKA_KOMPONENTA_VYSKA_PX * meritko)
    )


def vytvor_tonovou_masku(
    l_ch: np.ndarray,
    a_ch: np.ndarray,
    b_ch: np.ndarray,
    prah_chroma: float = 18.0,
    prah_tma: float = 55.0,
    min_podil: float = 0.004,
) -> np.ndarray:
    """Chrání velké jednolité plochy, jejichž tón se výrazně liší od papíru.

    Barevné desky (okrové či červené horniny), pruhy a tmavé plochy neobsahují žádný
    „inkoust“, který by našla detekce podle kontur, a normalizace pozadí by je
    vybílila. Hledají se proto souvislé plochy odlišné od papíru barvou nebo tmavostí;
    tenké čáry a písmo se při tom ztratí (eroze), takže text maskou není.
    Vrací měkkou masku 0.0–1.0 v rozlišení vstupu.
    """
    vyska, sirka = l_ch.shape
    mensi = 700.0 / max(vyska, sirka)
    if mensi >= 1.0:
        mensi = 1.0
    # nejdřív zmenšit každý kanál zvlášť (sloučení tří kanálů v plném rozlišení by u velkých
    # skenů zbytečně zdvojnásobilo spotřebu paměti)
    def zmensi(kanal):
        mensi_kanal = cv2.resize(kanal.astype(np.float32), None, fx=mensi, fy=mensi,
                                 interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(mensi_kanal, (0, 0), 1.5)

    l_s, a_s, b_s = zmensi(l_ch), zmensi(a_ch), zmensi(b_ch)
    svetle = l_s >= np.percentile(l_s, 50)  # ">=": jednobarevná stránka nesmí dát prázdný výběr
    l0, a0, b0 = (float(np.median(k[svetle])) for k in (l_s, a_s, b_s))
    jina_barva = np.hypot(a_s - a0, b_s - b0) > prah_chroma
    odlisne = (jina_barva | (l_s < l0 - prah_tma)).astype(np.uint8)
    if not np.any(odlisne):
        return np.zeros((vyska, sirka), np.float32)
    k = max(3, int(round(0.012 * l_s.shape[1]))) | 1
    jadro = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    jadro_zpet = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k + 2, k + 2))
    jadro_cele = cv2.erode(odlisne, jadro)
    pocet, popisky, statistiky, _ = cv2.connectedComponentsWithStats(jadro_cele, connectivity=8)
    minimum = odlisne.size * min_podil
    velke = np.zeros(pocet, bool)
    velke[1:] = statistiky[1:, cv2.CC_STAT_AREA] >= minimum
    drzet = velke[popisky].astype(np.uint8)
    if not np.any(drzet):
        return np.zeros((vyska, sirka), np.float32)
    maska = cv2.dilate(drzet, jadro_zpet) & odlisne
    maska = cv2.morphologyEx(maska, cv2.MORPH_CLOSE, jadro)
    mekka = cv2.GaussianBlur(maska.astype(np.float32), (0, 0), 2.0)
    return np.clip(cv2.resize(mekka, (sirka, vyska), interpolation=cv2.INTER_LINEAR), 0.0, 1.0)


def _odecti_posun_bez_preteceni(kanal: np.ndarray, posun: float, vaha: np.ndarray) -> np.ndarray:
    """Odečte posun barvy papíru, ale nikdy za neutrální hodnotu 128.

    Šedé či modravé pixely (okraj skeneru, stín) by jinak odečtením žlutého nádechu
    „přeskočily“ na opačnou stranu a získaly modrý nádech.
    """
    d = posun * vaha
    if posun >= 0:
        d = np.clip(d, 0.0, np.maximum(kanal - 128.0, 0.0))
    else:
        d = np.clip(d, np.minimum(kanal - 128.0, 0.0), 0.0)
    return kanal - d


def vytvor_masku_ilustraci(
    l_ch: np.ndarray,
    min_plocha_px: int = 8000,
    rozostreni_okraje: int = 21,
    meritko: float = 1.0,
) -> np.ndarray:
    """Detekuje ilustrace, dřevoryty, razítka, tabulky a velké iniciály na stránce.

    Výchozí rozměry (v pixelech) platí pro referenční DPI; parametr meritko je
    přepočítává na skutečné rozlišení (plochy s druhou mocninou).
    """
    min_plocha_px_vypoctena = float(min_plocha_px) * meritko * meritko
    rozostreni_okraje = _licha(rozostreni_okraje * meritko)

    binarni = cv2.adaptiveThreshold(
        l_ch,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        blockSize=_licha(51 * meritko),
        C=15,
    )

    # Okraj skeneru slévá obsah s hranou snímku do jediného útvaru přes celou stránku
    # (ten se pak jako příliš velký zahodí a ilustrace či desky zůstanou bez ochrany).
    okraj = max(2, int(round(0.012 * max(l_ch.shape))))
    binarni[:okraj, :] = 0
    binarni[-okraj:, :] = 0
    binarni[:, :okraj] = 0
    binarni[:, -okraj:] = 0

    sliti = max(1, int(round(15 * meritko)))
    kernel_sliti = cv2.getStructuringElement(cv2.MORPH_RECT, (sliti, sliti))
    slite_bloky = cv2.morphologyEx(binarni, cv2.MORPH_CLOSE, kernel_sliti)

    kontury, _ = cv2.findContours(
        slite_bloky, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
    )
    maska = np.zeros_like(l_ch, dtype=np.uint8)

    vyska_stranky, sirka_stranky = l_ch.shape
    max_plocha = vyska_stranky * sirka_stranky * 0.85

    for cnt in kontury:
        plocha = cv2.contourArea(cnt)
        if min_plocha_px_vypoctena < plocha < max_plocha:
            x, y, w, h = cv2.boundingRect(cnt)
            pomer_stran = max(w / max(h, 1), h / max(w, 1))
            if pomer_stran < 15.0 and _vypada_jako_ilustrace(
                binarni[y : y + h, x : x + w], meritko
            ):
                pad = max(1, int(round(12 * meritko)))
                x1, y1 = max(0, x - pad), max(0, y - pad)
                x2, y2 = min(sirka_stranky, x + w + pad), min(
                    vyska_stranky, y + h + pad
                )
                cv2.rectangle(maska, (x1, y1), (x2, y2), 255, -1)

    return (
        cv2.GaussianBlur(
            maska, (rozostreni_okraje, rozostreni_okraje), 0
        ).astype(np.float32)
        / 255.0
    )


# ==============================================================================
# 2. RYCHLÝ ODHAD NEROVNOMĚRNÉHO POZADÍ (4× ZMENŠENÝ OBRAZ)
# ==============================================================================
def odhadni_pozadi_rychle(
    l_ch_uint8: np.ndarray, velikost_jadra: int = 51, meritko: float = 0.25
) -> np.ndarray:
    """Odhadne nerovnoměrné pozadí papíru na zmenšeném obrazu."""
    vyska, sirka = l_ch_uint8.shape

    if min(vyska, sirka) < 200 or meritko >= 1.0:
        jadro_lich = (
            velikost_jadra if velikost_jadra % 2 == 1 else velikost_jadra + 1
        )
        kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (jadro_lich, jadro_lich)
        )
        pozadi = cv2.dilate(l_ch_uint8, kernel)
        return cv2.GaussianBlur(
            pozadi, (jadro_lich, jadro_lich), 0
        ).astype(np.float32)

    nova_sirka = max(1, int(round(sirka * meritko)))
    nova_vyska = max(1, int(round(vyska * meritko)))
    l_male = cv2.resize(
        l_ch_uint8, (nova_sirka, nova_vyska), interpolation=cv2.INTER_AREA
    )

    jadro_male = max(3, int(round(velikost_jadra * meritko)))
    if jadro_male % 2 == 0:
        jadro_male += 1

    kernel_maly = cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (jadro_male, jadro_male)
    )
    pozadi_male = cv2.dilate(l_male, kernel_maly)
    pozadi_male = cv2.GaussianBlur(
        pozadi_male, (jadro_male, jadro_male), 0
    )

    pozadi_plne = cv2.resize(
        pozadi_male, (sirka, vyska), interpolation=cv2.INTER_LINEAR
    )
    return pozadi_plne.astype(np.float32)


# ==============================================================================
# 3. POTLAČENÍ PROSVÍTÁNÍ Z DRUHÉ STRANY (BLEED-THROUGH)
# ==============================================================================
def potlac_prosvitani(
    l_normalizovane: np.ndarray,
    maska_ilustraci: np.ndarray,
    cilovy_jas_papiru: float = 248.0,
    sila_potlaceni: float = 0.85,
    prah_duchu: float = 175.0,
    meritko: float = 1.0,
) -> np.ndarray:
    """Potlačí prosvítání textu z rubu stránky při ochraně tenkých tahů hlavního písma."""
    if sila_potlaceni <= 0.0:
        return l_normalizovane

    jadro_hlavniho_textu = (l_normalizovane < (prah_duchu - 25.0)).astype(
        np.uint8
    ) * 255
    # Světlý strojopis (vybledlá páska, kopie) je jako celek světlejší než práh, ale tenké
    # tahy jsou ostré a výrazně tmavší než okolní papír; prosvítající „duchy“ jsou naopak
    # rozmazané a slabě kontrastní. Takové tahy se proto také chrání (černý klobouk = rozdíl
    # mezi uzavřením a obrazem, tedy tmavost úzkých tahů vůči okolí).
    k_tahu = _licha(11 * meritko, 5)
    tenky_tah = cv2.morphologyEx(
        l_normalizovane.astype(np.float32), cv2.MORPH_BLACKHAT,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_tahu, k_tahu)),
    )
    jadro_hlavniho_textu = np.maximum(
        jadro_hlavniho_textu, (tenky_tah > KONTRAST_TENKEHO_TAHU).astype(np.uint8) * 255
    )
    k_ochrany = _licha(5 * meritko)
    kernel_ochrana = cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (k_ochrany, k_ochrany)
    )
    ochrana_okoli_textu = cv2.dilate(jadro_hlavniho_textu, kernel_ochrana)
    ochrana_okoli_textu = (
        cv2.GaussianBlur(
            ochrana_okoli_textu, (k_ochrany, k_ochrany), 0
        ).astype(np.float32)
        / 255.0
    )

    rozsah = max(cilovy_jas_papiru - prah_duchu, 1.0)
    vaha_prosvitani = np.clip((l_normalizovane - prah_duchu) / rozsah, 0.0, 1.0)
    vaha_prosvitani = (
        vaha_prosvitani * vaha_prosvitani * (3.0 - 2.0 * vaha_prosvitani)
    )

    ucinna_vaha = (
        vaha_prosvitani
        * (1.0 - maska_ilustraci)
        * (1.0 - ochrana_okoli_textu)
        * sila_potlaceni
    )

    l_vycistene = (
        l_normalizovane * (1.0 - ucinna_vaha) + cilovy_jas_papiru * ucinna_vaha
    )
    return np.clip(l_vycistene, 0, 255)


# ==============================================================================
# 4. BEZPEČNÉ SROVNÁNÍ NÁKLONU (DESKEW ODOLNÝ VŮČI OTOČENÝM TABULKÁM)
# ==============================================================================
def zjisti_uhel_naklonu(
    l_ch_uint8: np.ndarray,
    maska_ilustraci: np.ndarray | None = None,
    max_uhel: float = 10.0,
    krok_uhlu: float = 0.25,
) -> float:
    """Zjistí drobný úhel naklonění skenu v rozmezí [-max_uhel, +max_uhel]."""
    vyska, sirka = l_ch_uint8.shape
    if vyska < MIN_ROZMER_STRANKY_PX or sirka < MIN_ROZMER_STRANKY_PX:
        return 0.0

    meritko = 600.0 / max(vyska, 1)
    if meritko < 1.0:
        nove_w = max(1, int(sirka * meritko))
        nove_h = max(1, int(vyska * meritko))
        l_male = cv2.resize(
            l_ch_uint8, (nove_w, nove_h), interpolation=cv2.INTER_AREA
        )
        if maska_ilustraci is not None:
            maska_mala = cv2.resize(
                maska_ilustraci, (nove_w, nove_h), interpolation=cv2.INTER_AREA
            )
        else:
            maska_mala = np.zeros_like(l_male, dtype=np.float32)
    else:
        l_male = l_ch_uint8
        maska_mala = (
            maska_ilustraci
            if maska_ilustraci is not None
            else np.zeros_like(l_male, dtype=np.float32)
        )

    binarni = cv2.adaptiveThreshold(
        l_male,
        1,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        blockSize=25,
        C=12,
    )

    binarni[maska_mala > 0.3] = 0

    h, w = binarni.shape
    pad_y, pad_x = int(h * 0.05), int(w * 0.05)
    vyrez = binarni[pad_y : h - pad_y, pad_x : w - pad_x]

    if vyrez.size == 0 or np.sum(vyrez) < 150:
        return 0.0

    uhly = np.arange(-max_uhel, max_uhel + krok_uhlu, krok_uhlu)
    nejlepsi_uhel = 0.0
    max_skore = -1.0
    stred = (vyrez.shape[1] / 2.0, vyrez.shape[0] / 2.0)

    for uhel in uhly:
        rot_mat = cv2.getRotationMatrix2D(stred, float(uhel), 1.0)
        otoceno = cv2.warpAffine(
            vyrez,
            rot_mat,
            (vyrez.shape[1], vyrez.shape[0]),
            flags=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        skore = float(np.var(np.sum(otoceno, axis=1, dtype=np.float32)))
        if skore > max_skore:
            max_skore = skore
            nejlepsi_uhel = float(uhel)

    jemne_uhly = np.arange(nejlepsi_uhel - 0.25, nejlepsi_uhel + 0.30, 0.05)
    for uhel in jemne_uhly:
        rot_mat = cv2.getRotationMatrix2D(stred, float(uhel), 1.0)
        otoceno = cv2.warpAffine(
            vyrez,
            rot_mat,
            (vyrez.shape[1], vyrez.shape[0]),
            flags=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        skore = float(np.var(np.sum(otoceno, axis=1, dtype=np.float32)))
        if skore > max_skore:
            max_skore = skore
            nejlepsi_uhel = float(uhel)

    return round(nejlepsi_uhel, 2)


def srovnej_naklon_bezpecne(
    img_bgr: np.ndarray,
    maska_ilustraci: np.ndarray | None = None,
    barva_okraje: tuple[int, int, int] = (248, 248, 248),
) -> tuple[np.ndarray, float]:
    """Narovná stránku o zjištěný úhel náklonu a vzniklé rohy vyplní barvou pozadí."""
    l_ch = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)[:, :, 0]
    uhel = zjisti_uhel_naklonu(l_ch, maska_ilustraci=maska_ilustraci)

    if abs(uhel) < 0.15:
        return img_bgr, 0.0

    vyska, sirka = img_bgr.shape[:2]
    stred = (sirka / 2.0, vyska / 2.0)

    rad = np.deg2rad(abs(uhel))
    nova_sirka = int(round(sirka * np.cos(rad) + vyska * np.sin(rad)))
    nova_vyska = int(round(vyska * np.cos(rad) + sirka * np.sin(rad)))

    rot_mat = cv2.getRotationMatrix2D(stred, uhel, 1.0)
    rot_mat[0, 2] += (nova_sirka - sirka) / 2.0
    rot_mat[1, 2] += (nova_vyska - vyska) / 2.0

    narovnano = cv2.warpAffine(
        img_bgr,
        rot_mat,
        (nova_sirka, nova_vyska),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=barva_okraje,
    )
    return narovnano, uhel


# ==============================================================================
# 5. HLAVNÍ ČISTICÍ PIPELINE PRO JEDNU STRÁNKU
# ==============================================================================
def vycisti_ilustrace_setrne(
    l_ch: np.ndarray,
    a_ch: np.ndarray,
    b_ch: np.ndarray,
    maska_ilustraci: np.ndarray,
    posun_a: float,
    posun_b: float,
    cilovy_jas_papiru: float = 248.0,
    sila_ilustraci: float = 0.0,
    zachovat_barvy: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Šetrně vyčistí podklad uvnitř ilustrací (bez ztráty polotónů, šrafování a barev).

    Pracuje jen uvnitř masky ilustrací a nezávisle na čištění textu:
    - jas: 95. percentil jasu v ilustraci se plynule přitáhne k cílovému jasu papíru
      (násobením, takže tmavé tahy zůstanou tmavé a nic se neořezává);
    - barva: žlutý nádech papíru se odečte jen ve světlých místech, sytě vybarvené
      a tmavé plochy (okr, červenohnědá...) zůstanou nedotčené.
    sila_ilustraci 0.0 vrací vstup beze změny, 1.0 je nejsilnější čištění.
    Vstupem mají být původní kanály; vrací (l, a, b) celého obrazu.
    """
    sila = float(np.clip(sila_ilustraci, 0.0, 1.0))
    oblast = maska_ilustraci > 0.2
    if sila <= 0.0 or not np.any(oblast):
        return l_ch, a_ch, b_ch

    p95 = float(np.percentile(l_ch[oblast], 95))
    if 160.0 < p95 < cilovy_jas_papiru:
        koef = 1.0 + ((cilovy_jas_papiru / p95) - 1.0) * (0.65 * sila)
        l_ilustrace = np.clip(l_ch * koef, 0.0, 255.0)
    else:
        l_ilustrace = l_ch

    if zachovat_barvy:
        vaha_svetel = np.clip((l_ch - 130.0) / 100.0, 0.0, 1.0)
        vaha_barvy = sila * 0.75 * vaha_svetel
        a_ilustrace = _odecti_posun_bez_preteceni(a_ch, posun_a, vaha_barvy)
        b_ilustrace = _odecti_posun_bez_preteceni(b_ch, posun_b, vaha_barvy)
    else:
        a_ilustrace, b_ilustrace = a_ch, b_ch

    # plynulé prolnutí přes měkkou masku
    return (
        l_ch * (1.0 - maska_ilustraci) + l_ilustrace * maska_ilustraci,
        a_ch * (1.0 - maska_ilustraci) + a_ilustrace * maska_ilustraci,
        b_ch * (1.0 - maska_ilustraci) + b_ilustrace * maska_ilustraci,
    )


def _hladky_krok(x: np.ndarray, od: float, do: float) -> np.ndarray:
    """0 pro x <= od, 1 pro x >= do, mezi tím plynule."""
    t = np.clip((x - od) / max(do - od, 1e-6), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def vyjmi_papir_z_ochrany(
    maska: np.ndarray,
    l_ch: np.ndarray,
    a_ch: np.ndarray,
    b_ch: np.ndarray,
    l0: float,
    a0: float,
    b0: float,
) -> np.ndarray:
    """Z masky chráněných ilustrací vyjme papír, aby se čistil jako zbytek stránky.

    Chráněná plocha je obdélník či jiný tvar kolem ilustrace; papír v ní (u desek mezi
    horninami, v rozích ořezaných fotografií, v tabulkách) by jinak zůstal žlutý či šedý.
    Za papír se bere hladká plocha s barvou a jasem blízkými papíru stránky, která souvisí
    s papírem mimo ilustraci (i přes tenký rámeček). Barevný a tmavý obsah a plochy
    s texturou (šrafy, rastr) zůstávají chráněné. Bez papíru mimo ilustrace (obraz přes
    celou stránku) se maska nemění.
    """
    if not np.any(maska > 0.1):
        return maska
    if float(np.hypot(a0 - 128.0, b0 - 128.0)) < MIN_NADECH_PAPIRU:
        # Papír bez barevného nádechu (šedá či bílá stránka) nelze od světlého obsahu fotografií
        # spolehlivě odlišit; světlé části snímků by se vybílily. Taková strana se nemění.
        return maska
    vyska, sirka = maska.shape
    mensi = min(1.0, 1200.0 / max(vyska, sirka))

    def zmensi(kanal):
        return cv2.resize(kanal.astype(np.float32), None, fx=mensi, fy=mensi,
                          interpolation=cv2.INTER_AREA)

    l_s, a_s, b_s, m_s = zmensi(l_ch), zmensi(a_ch), zmensi(b_ch), zmensi(maska)
    l_s = cv2.GaussianBlur(l_s, (0, 0), 1.0)
    odchylka_barvy = np.hypot(a_s - a0, b_s - b0)
    tmavsi = l0 - l_s
    textura = cv2.GaussianBlur(np.abs(l_s - cv2.GaussianBlur(l_s, (0, 0), 1.5)), (0, 0), 2.0)
    papir = ((1.0 - _hladky_krok(odchylka_barvy, 7.0, 15.0))
             * (1.0 - _hladky_krok(tmavsi, 14.0, 32.0))
             * (1.0 - _hladky_krok(textura, 3.0, 8.0)))
    # souvislost s papírem mimo ilustrace; tenké čáry (rámeček) se pro tento účel přemostí
    k = max(3, int(round(0.006 * l_s.shape[1]))) | 1
    spojeny = cv2.morphologyEx((papir > 0.5).astype(np.uint8), cv2.MORPH_CLOSE,
                               cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    pocet, popisky = cv2.connectedComponents(spojeny, connectivity=8)
    zdroje = (spojeny > 0) & (m_s < 0.1)
    if pocet <= 1 or not np.any(zdroje):
        return maska
    platne = np.unique(popisky[zdroje])
    platne = platne[platne > 0]
    souvisi = np.isin(popisky, platne).astype(np.float32)
    vaha_s = papir * cv2.GaussianBlur(souvisi, (0, 0), 1.5)

    # Text a linky ležící na papíru (tabulky, popisky) se čistí také jako text, aby neměly
    # žlutý nádech. Šrafy, rastr fotografií a barevný obsah zůstávají chráněné: jejich okolí
    # není převážně papír.
    kt = max(5, int(round(0.008 * l_s.shape[1]))) | 1
    tenke = cv2.morphologyEx(l_s, cv2.MORPH_CLOSE,
                             cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kt, kt))) - l_s
    tenke = _hladky_krok(tenke, 18.0, 40.0)
    podil_papiru = cv2.GaussianBlur((papir > 0.5).astype(np.float32), (0, 0),
                                    0.010 * l_s.shape[1])
    barevnost = np.hypot(a_s - 128.0, b_s - 128.0)
    inkoust = (tenke * _hladky_krok(podil_papiru, 0.55, 0.80)
               * (1.0 - _hladky_krok(barevnost, 35.0, 55.0)))
    inkoust = np.clip(cv2.GaussianBlur(inkoust, (0, 0), 1.2) * 1.6, 0.0, 1.0)

    vaha = cv2.resize(np.maximum(vaha_s, inkoust), (sirka, vyska),
                      interpolation=cv2.INTER_LINEAR)
    return maska * (1.0 - np.clip(vaha, 0.0, 1.0))


def vyjmi_lokalni_papir(
    maska: np.ndarray, l_ch: np.ndarray, a_ch: np.ndarray, b_ch: np.ndarray, l0: float,
) -> np.ndarray:
    """Z chráněných oblastí vyjme papír s vlastním odstínem (nalepené štítky, razítka, šedé pruhy).

    Chráněná oblast (např. rukopis přes psaný text) může ležet na šedším či jinak tónovaném
    podkladu, než má zbytek stránky; globální vyjmutí papíru ho nepozná a podklad by zůstal
    jako šedá skvrna. Papír se proto odhaduje pro každou oblast zvlášť (světlé 85. percentil)
    a bere se hladká plocha s jasem a barvou blízkou tomuto lokálnímu papíru. Oblast se mění
    jen když je dost světlá, nebarevná, převážně hladká a obsahuje tenké tmavé tahy (text),
    takže fotografie, tmavé a barevné plochy zůstávají beze změny.
    """
    if not np.any(maska > 0.3):
        return maska
    vyska, sirka = maska.shape
    mensi = min(1.0, 1200.0 / max(vyska, sirka))

    def zmensi(kanal):
        return cv2.resize(kanal.astype(np.float32), None, fx=mensi, fy=mensi,
                          interpolation=cv2.INTER_AREA)

    l_s, a_s, b_s, m_s = zmensi(l_ch), zmensi(a_ch), zmensi(b_ch), zmensi(maska)
    l_s = cv2.GaussianBlur(l_s, (0, 0), 1.0)
    textura = cv2.GaussianBlur(np.abs(l_s - cv2.GaussianBlur(l_s, (0, 0), 1.5)), (0, 0), 2.0)
    kt = max(5, int(round(0.008 * l_s.shape[1]))) | 1
    tenke = cv2.morphologyEx(l_s, cv2.MORPH_CLOSE,
                             cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kt, kt))) - l_s
    chraneno = m_s > 0.5
    glatke = (chraneno & (textura < 4.0) & (l_s >= max(140.0, 0.6 * l0))).astype(np.uint8)
    glatke = cv2.morphologyEx(glatke, cv2.MORPH_CLOSE,
                              cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kt, kt)))
    pocet, popisky = cv2.connectedComponents(glatke, connectivity=8)
    vaha = np.zeros_like(l_s)
    minimum = 0.0015 * l_s.size
    for i in range(1, pocet):
        oblast = popisky == i
        if oblast.sum() < minimum:
            continue
        jadro = oblast & (textura < 4.0)
        if not np.any(jadro):
            continue
        l_loc = float(np.median(l_s[jadro]))
        a_loc, b_loc = float(np.median(a_s[jadro])), float(np.median(b_s[jadro]))
        if float(np.hypot(a_loc - 128.0, b_loc - 128.0)) > 25.0:
            continue  # barevná plocha
        papir = ((1.0 - _hladky_krok(np.hypot(a_s - a_loc, b_s - b_loc), 7.0, 15.0))
                 * (1.0 - _hladky_krok(np.abs(l_loc - l_s), 10.0, 24.0))
                 * (1.0 - _hladky_krok(textura, 3.0, 8.0)))
        podil_papiru = float(np.mean(papir[oblast] > 0.5))
        if podil_papiru < 0.35 or float(np.mean(tenke[oblast] > 25.0)) < 0.004:
            continue  # bez textu na podkladu (fotografie) se nic nemění
        # celý uzavřený podklad (i okolí písma); text na něm vyčistí běžná cesta
        rozsirena = cv2.dilate(oblast.astype(np.uint8), cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (2 * kt + 1, 2 * kt + 1))) > 0
        vaha[rozsirena] = 1.0
    if not np.any(vaha > 0):
        return maska
    vaha = cv2.resize(cv2.GaussianBlur(vaha, (0, 0), 1.5), (sirka, vyska),
                      interpolation=cv2.INTER_LINEAR)
    return maska * (1.0 - np.clip(vaha, 0.0, 1.0))


def zjisti_okrajove_steny(l_ch: np.ndarray) -> np.ndarray | None:
    """Najde tmavé jednolité plochy navazující na okraj snímku (stín či pozadí skeneru).

    Typicky černý pruh při hraně, utržený cíp mimo list nebo stín při hřbetu. Plocha musí
    být tmavá, hladká (bez textury fotografie) a menší než ~12 % stránky. Vrací měkkou
    masku v plném rozlišení, nebo None. Tuto masku čtenář nahradí barvou papíru.
    """
    vyska, sirka = l_ch.shape
    mensi = min(1.0, 600.0 / max(vyska, sirka))
    l_s = cv2.GaussianBlur(cv2.resize(l_ch.astype(np.float32), None, fx=mensi, fy=mensi,
                                      interpolation=cv2.INTER_AREA), (0, 0), 1.2)
    papir = float(np.percentile(l_s, 60))
    if papir < 130.0:
        return None  # celá stránka je tmavá (deska), nic k odstranění
    tmave = (l_s < min(0.40 * papir, 95.0)).astype(np.uint8)
    pocet, lab, st, _ = cv2.connectedComponentsWithStats(tmave, connectivity=8)
    h, w = tmave.shape
    maska = np.zeros_like(tmave)
    for i in range(1, pocet):
        x, y, bw, bh, plocha = st[i]
        if not (x == 0 or y == 0 or x + bw >= w or y + bh >= h):
            continue
        if plocha < 0.0015 * h * w or plocha > 0.12 * h * w:
            continue
        oblast = lab == i
        jadro = cv2.erode(oblast.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=2) > 0
        vzorek = l_s[jadro] if np.any(jadro) else l_s[oblast]
        if float(np.std(vzorek)) > 12.0:  # fotografie či tmavý tisk mají texturu, stín je hladký
            continue
        maska[oblast] = 1
    if not np.any(maska):
        return None
    k = max(3, int(round(0.012 * w))) | 1  # polostín na okraji stínu
    jadro_stinu = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1))
    rozsirena = cv2.dilate(maska, jadro_stinu)
    rozsirena = rozsirena & (l_s < 0.9 * papir).astype(np.uint8)
    rozsirena = np.maximum(rozsirena, maska)
    mekka = cv2.GaussianBlur(rozsirena.astype(np.float32), (0, 0), 1.5)
    return np.clip(cv2.resize(mekka, (sirka, vyska), interpolation=cv2.INTER_LINEAR), 0.0, 1.0)


def je_deska_nebo_tmava_strana(img_bgr: np.ndarray) -> bool:
    """Rozpozná desky a jiné převážně tmavé či barevné strany (látka, kůže, zlacený titul).

    Takovou stranu čištění „na papír“ zničí (bílé svatozáře kolem písma, šedá látka).
    Papír = světlá nenasycená plocha; když jí je méně než ~15 % strany, jde o desku.
    """
    vyska, sirka = img_bgr.shape[:2]
    mensi = min(1.0, 400.0 / max(vyska, sirka))
    male = cv2.resize(img_bgr, None, fx=mensi, fy=mensi, interpolation=cv2.INTER_AREA)
    lab = cv2.cvtColor(male, cv2.COLOR_BGR2LAB).astype(np.float32)
    jas = lab[..., 0]
    chroma = np.hypot(lab[..., 1] - 128.0, lab[..., 2] - 128.0)
    p50, p90 = (float(v) for v in np.percentile(jas, (50, 90)))
    # a) nikde žádný světlý papír (tmavá látka či kůže, i když málo sytá)
    if p90 < 165.0 and p50 < 150.0:
        return True
    # b) sytě barevná plocha a téměř žádný světlý nenasycený papír
    papirove = (jas >= 170.0) & (chroma < 30.0)
    return float(papirove.mean()) < 0.15 and float(np.median(chroma)) > 25.0


def _vymen_za_papir(lab: np.ndarray, maska: np.ndarray, l_papiru: float) -> None:
    """Nahradí pixely masky (L, a, b) neutrálním papírem, polostín plynule."""
    m = maska[..., None]
    cil = np.array([l_papiru, 128.0, 128.0], np.float32)
    lab[:] = lab * (1.0 - m) + cil * m


def _cerny_bod_textu(l_normalizovane: np.ndarray, maska_ilustraci: np.ndarray) -> float:
    """Černý bod (0–1) pro kontrastní křivku textu.

    Obvykle 0.04. U nízkokontrastních stran (fotografie šedé stránky, vybledlý tisk) je
    nejtmavší text jen středně šedý; černý bod se pak posune k jeho tmavosti, aby po
    čištění nezůstal šedý. Strany bez dostatku textu a strany s tmavým textem se nemění.
    """
    vzorek = l_normalizovane[::4, ::4][maska_ilustraci[::4, ::4] < 0.1]
    if vzorek.size == 0:
        return 0.04
    ink = vzorek < 160.0
    if float(ink.mean()) < 0.002:  # téměř bez textu
        return 0.04
    nejtmavsi = float(np.percentile(vzorek[ink], 1.0))  # tmavost běžného černého textu
    if nejtmavsi <= 30.0:
        return 0.04
    return float(np.clip(0.9 * nejtmavsi / 255.0, 0.04, 0.40))


def vycisti_stranku_komplet(
    img_bgr: np.ndarray,
    sila_odzlouteni: float = 0.9,
    sila_bleed_through: float = 0.85,
    prah_bleed_through: float = 175.0,
    sila_ilustraci: float = 0.0,
    puvodni_ilustrace: bool = False,
    velikost_jadra: int = 51,
    cilovy_jas_papiru: int = 248,
    meritko_pozadi: float = 0.25,
    povolit_deskew: bool = True,
    zachovat_barvy: bool = True,
    dpi: float | None = None,
    rozpoznat_desky: bool = True,
    odstranit_steny: bool = True,
) -> tuple[np.ndarray, dict]:
    """Kompletní zpracování jednoho samostatného listu.

    sila_ilustraci: síla šetrného čištění ilustrací 0.0–1.0 (0 = dosavadní zacházení:
    barvy ilustrace zůstanou původní). puvodni_ilustrace: ilustrace ponechat přesně
    v původním stavu (jen text kolem se vyčistí).
    dpi: rozlišení, ve kterém je list načtený. Podle něj se přepočítají všechny
    pixelové parametry (velikost jader apod.), takže výsledek je při různém
    rozlišení stejný. Pokud není známo (None), odhadne se z rozměrů obrázku.
    """
    if dpi is None:
        dpi = odhadni_dpi_z_rozmeru(img_bgr)
    meritko = meritko_podle_dpi(dpi)
    velikost_jadra = max(3, int(round(velikost_jadra * meritko)))

    if rozpoznat_desky and je_deska_nebo_tmava_strana(img_bgr):
        return img_bgr, {"dpi_cisteni": round(float(dpi)), "deska": 1.0,
                         "uhel_deskew": 0.0, "podil_ilustraci_procenta": 0.0}

    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    steny = zjisti_okrajove_steny(lab[..., 0]) if odstranit_steny else None
    if steny is not None:
        okolni = lab[..., 0][steny < 0.01]
        _vymen_za_papir(lab, steny, float(np.percentile(okolni, 60)) if okolni.size else 235.0)
    l_ch, a_ch, b_ch = cv2.split(lab)
    l_ch_uint8 = np.clip(l_ch, 0, 255).astype(np.uint8)

    maska_ilustraci = np.maximum(
        vytvor_masku_ilustraci(l_ch_uint8, meritko=meritko),
        vytvor_tonovou_masku(l_ch, a_ch, b_ch),
    )
    platny_papir = (maska_ilustraci < 0.1) & (l_ch > np.percentile(l_ch, 40))

    if np.any(platny_papir):
        posun_a = np.median(a_ch[platny_papir]) - 128.0
        posun_b = np.median(b_ch[platny_papir]) - 128.0
        prumerny_jas_papiru = np.median(l_ch[platny_papir])
    else:
        posun_a = np.median(a_ch) - 128.0
        posun_b = np.median(b_ch) - 128.0
        prumerny_jas_papiru = np.median(l_ch)

    # Papír uvnitř chráněných ploch se čistí jako zbytek stránky (zbývá chráněný obsah)
    maska_ilustraci = vyjmi_papir_z_ochrany(
        maska_ilustraci, l_ch, a_ch, b_ch,
        float(prumerny_jas_papiru), 128.0 + float(posun_a), 128.0 + float(posun_b),
    )

    maska_ilustraci = vyjmi_lokalni_papir(
        maska_ilustraci, l_ch, a_ch, b_ch, float(prumerny_jas_papiru))

    if zachovat_barvy:
        vaha_korekce_barev = (1.0 - maska_ilustraci) * sila_odzlouteni
        a_korigovane = _odecti_posun_bez_preteceni(a_ch, posun_a, vaha_korekce_barev)
        b_korigovane = _odecti_posun_bez_preteceni(b_ch, posun_b, vaha_korekce_barev)
    else:
        # Černobílý výstup: barevné kanály se stejně zahodí, nemá smysl je opravovat
        a_korigovane = np.full_like(l_ch, 128.0)
        b_korigovane = np.full_like(l_ch, 128.0)

    pozadi = odhadni_pozadi_rychle(
        l_ch_uint8, velikost_jadra=velikost_jadra, meritko=meritko_pozadi
    )

    pozadi_bezpecne = (
        pozadi * (1.0 - maska_ilustraci)
        + prumerny_jas_papiru * maska_ilustraci
    )
    pozadi_bezpecne = np.maximum(pozadi_bezpecne, 1.0)
    l_normalizovane = np.clip(
        (l_ch / pozadi_bezpecne) * cilovy_jas_papiru, 0, 255
    )

    l_bez_duchu = potlac_prosvitani(
        l_normalizovane=l_normalizovane,
        maska_ilustraci=maska_ilustraci,
        cilovy_jas_papiru=float(cilovy_jas_papiru),
        sila_potlaceni=sila_bleed_through,
        prah_duchu=prah_bleed_through,
        meritko=meritko,
    )

    if zachovat_barvy:
        # jen u barevného výstupu (u černobílého by šlo o zbytečná pole v plném rozlišení)
        rozdil_jasu = np.clip(
            (l_bez_duchu - l_normalizovane) / max(cilovy_jas_papiru, 1.0), 0.0, 1.0
        )
        desaturace_duchu = np.clip(rozdil_jasu * 3.0, 0.0, 1.0) * (
            1.0 - maska_ilustraci
        )
        a_korigovane = 128.0 + (a_korigovane - 128.0) * (1.0 - desaturace_duchu)
        b_korigovane = 128.0 + (b_korigovane - 128.0) * (1.0 - desaturace_duchu)

    lut = np.arange(256, dtype=np.float32) / 255.0
    cerny_bod = _cerny_bod_textu(l_bez_duchu, maska_ilustraci)
    lut = np.clip((lut - cerny_bod) / (0.93 - cerny_bod), 0.0, 1.0)
    lut = np.power(lut, 1.15) * 255.0
    l_ostry_text = cv2.LUT(l_bez_duchu.astype(np.uint8), lut).astype(np.float32)

    # Podoba ilustrací je zcela nezávislá na textu
    if puvodni_ilustrace:
        l_ilu, a_ilu, b_ilu = l_ch, a_ch, b_ch  # přesně původní pixely
    elif sila_ilustraci > 0.0:
        # základem je stejný jas jako u výchozího zpracování (přizpůsobený papíru stránky),
        # jinak by papír v chráněných plochách zůstal tmavší než okolní vyčištěná stránka
        l_ilu, a_ilu, b_ilu = vycisti_ilustrace_setrne(
            l_bez_duchu, a_ch, b_ch, maska_ilustraci, posun_a, posun_b,
            float(cilovy_jas_papiru), sila_ilustraci, zachovat_barvy,
        )
    else:
        l_ilu, a_ilu, b_ilu = l_bez_duchu, a_korigovane, b_korigovane
    if not zachovat_barvy:
        a_ilu = b_ilu = np.full_like(l_ch, 128.0)

    w_text = 1.0 - maska_ilustraci
    # Barva okrajových pixelů (přechod ilustrace/papír, okraj písma) se bere převážně
    # z vyčištěné varianty, jinak by kolem písma zůstal žlutý svit.
    maska_barvy_ilu = _hladky_krok(maska_ilustraci, 0.35, 0.85)
    l_final = l_ostry_text * w_text + l_ilu * maska_ilustraci
    a_final = a_korigovane * (1.0 - maska_barvy_ilu) + a_ilu * maska_barvy_ilu
    b_final = b_korigovane * (1.0 - maska_barvy_ilu) + b_ilu * maska_barvy_ilu

    vysledek_lab = cv2.merge([
        np.clip(l_final, 0, 255),
        np.clip(a_final, 0, 255),
        np.clip(b_final, 0, 255),
    ]).astype(np.uint8)

    vysledek_bgr = cv2.cvtColor(vysledek_lab, cv2.COLOR_LAB2BGR)

    okraj_lab = np.uint8([[[cilovy_jas_papiru, 128, 128]]])
    okraj_bgr_tuple = tuple(
        int(c) for c in cv2.cvtColor(okraj_lab, cv2.COLOR_LAB2BGR)[0, 0]
    )

    uhel_narovnani = 0.0
    if povolit_deskew:
        vysledek_bgr, uhel_narovnani = srovnej_naklon_bezpecne(
            vysledek_bgr,
            maska_ilustraci=maska_ilustraci,
            barva_okraje=okraj_bgr_tuple,
        )

    if not zachovat_barvy:
        gray = cv2.cvtColor(vysledek_bgr, cv2.COLOR_BGR2GRAY)
        vysledek_bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)

    statistiky = {
        "dpi_cisteni": round(float(dpi)),
        "meritko_dpi": round(meritko, 2),
        "uhel_deskew": uhel_narovnani,
        "posun_zlute_b": round(float(posun_b), 2),
        "podil_ilustraci_procenta": round(
            float(np.mean(maska_ilustraci) * 100), 1
        ),
    }

    return vysledek_bgr, statistiky


# ==============================================================================
# 6. NAČÍTÁNÍ VSTUPŮ (PDF, OBRÁZKY, VÍCESTRÁNKOVÉ TIFFY, SLOŽKY)
# ==============================================================================
def _prirozene_razeni_klic(cesta: Path) -> list:
    """Klíč pro přirozené řazení souborů (strana_2.jpg před strana_10.jpg)."""
    casti = re.split(r"(\d+)", cesta.name.lower())
    return [int(c) if c.isdigit() else c for c in casti]


def _pil_na_bgr(im: Image.Image) -> np.ndarray:
    """Převede libovolný režim Pillow obrázku na 8bitové 3kanálové BGR.

    Průhlednost se prolne na bílý papír, 16bitové snímky se převedou na 8 bitů.
    """
    rezim = im.mode

    if rezim in ("I;16", "I;16L", "I;16B", "I;16N"):
        sediva = (np.asarray(im).astype(np.uint16) >> 8).astype(np.uint8)
        return cv2.cvtColor(sediva, cv2.COLOR_GRAY2BGR)

    if rezim in ("RGBA", "LA", "PA") or (
        rezim == "P" and "transparency" in im.info
    ):
        rgba = im.convert("RGBA")
        podklad = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        im = Image.alpha_composite(podklad, rgba).convert("RGB")
    elif rezim not in ("L", "RGB"):
        im = im.convert("RGB")

    pole = np.asarray(im)
    if pole.ndim == 2:
        return cv2.cvtColor(pole, cv2.COLOR_GRAY2BGR)
    return cv2.cvtColor(pole, cv2.COLOR_RGB2BGR)


_PIL_16BIT = ("I;16", "I;16L", "I;16B", "I;16N")


def _otevri_a_over_obrazek(im: Image.Image, cesta_obrazku: str, index_snimku: int) -> Image.Image:
    """Ověří rozlišení a číslo snímku, přepne na požadovaný snímek a použije EXIF orientaci."""
    pocet_snimku = getattr(im, "n_frames", 1)
    if index_snimku < 0 or index_snimku >= pocet_snimku:
        raise ValueError(f"Snímek {index_snimku} v souboru neexistuje: {cesta_obrazku}")
    if pocet_snimku > 1:
        im.seek(index_snimku)
    sirka0, vyska0 = im.size  # rozměr až u cílového snímku (snímky TIFFu se mohou lišit)
    if sirka0 * vyska0 > MAX_PIXELU_NACTENI:
        raise ValueError(
            f"Obrázek je příliš velký ({sirka0 * vyska0 / 1e6:.0f} Mpx, "
            f"maximum je {MAX_PIXELU_NACTENI // 1_000_000} Mpx)."
        )
    return ImageOps.exif_transpose(im)


def _zmenseni_podle_limitu(im: Image.Image) -> Image.Image:
    """Zmenší obrázek nad MAX_PIXELU_NA_STRANKU (16bitové režimy se zmenšují až v OpenCV)."""
    sirka, vyska = im.size
    pocet_px = sirka * vyska
    if pocet_px <= MAX_PIXELU_NA_STRANKU or im.mode in _PIL_16BIT:
        return im
    korekce = (MAX_PIXELU_NA_STRANKU / pocet_px) ** 0.5
    nova_w = max(MIN_ROZMER_STRANKY_PX, int(round(sirka * korekce)))
    nova_h = max(MIN_ROZMER_STRANKY_PX, int(round(vyska * korekce)))
    prusvitny = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
    if im.mode not in ("L", "RGB", "RGBA"):
        im = im.convert("RGBA" if prusvitny else "RGB")
    return im.resize((nova_w, nova_h), Image.Resampling.BOX)


def _nacti_obrazek_bezpecne(cesta_obrazku: str, index_snimku: int = 0) -> np.ndarray:
    """Načte obrázek (i vícestránkový TIFF) jako BGR a ohlídá maximální rozlišení.

    Používá Pillow místo cv2.imread, protože cv2.imread na Windows neumí cesty
    s diakritikou (např. 'Rozšířená kniha.jpg'), a Pillow navíc respektuje EXIF
    orientaci fotografií a umí vybrat jednotlivé snímky z TIFFu bez načtení všech.
    Obrázky nad MAX_PIXELU_NA_STRANKU se zmenšují už v Pillow (před převodem do BGR),
    aby se v paměti nedržely zbytečné kopie plného rozlišení.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(cesta_obrazku) as otevreny:
                im = _otevri_a_over_obrazek(otevreny, cesta_obrazku, index_snimku)
                im = _zmenseni_podle_limitu(im)
                img_bgr = _pil_na_bgr(im)
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(
            f"Poškozený nebo nečitelný obrázek: {cesta_obrazku} ({exc})"
        ) from exc

    vyska, sirka = img_bgr.shape[:2]
    if vyska < MIN_ROZMER_STRANKY_PX or sirka < MIN_ROZMER_STRANKY_PX:
        raise ValueError(f"Obrázek je příliš malý ({sirka}x{vyska} px).")

    pocet_pixelu = vyska * sirka
    if pocet_pixelu > MAX_PIXELU_NA_STRANKU:  # pojistka (např. 16bitové snímky)
        korekce = (MAX_PIXELU_NA_STRANKU / pocet_pixelu) ** 0.5
        nove_w = max(MIN_ROZMER_STRANKY_PX, int(round(sirka * korekce)))
        nove_h = max(MIN_ROZMER_STRANKY_PX, int(round(vyska * korekce)))
        img_bgr = cv2.resize(
            img_bgr, (nove_w, nove_h), interpolation=cv2.INTER_AREA
        )

    return img_bgr


def vyrenderuj_stranku_pdf(cesta_pdf: str, cislo_stranky: int, dpi: int) -> np.ndarray:
    """Vyrenderuje jednu stránku PDF do BGR pole (s ochranou proti obřím stranám)."""
    with pymupdf.open(cesta_pdf) as doc:
        stranka = doc.load_page(cislo_stranky)
        rect = stranka.rect
        if rect.width <= 0 or rect.height <= 0:
            raise ValueError("Stránka PDF má nulové rozměry.")

        meritko_dpi = dpi / 72.0
        # Některá PDF (zejména sestavená z fotografií) mají u stran nesmyslně velký rozměr
        # (stovky bodů na palec naopak), takže vykreslení na zadané DPI by dalo obraz o desítkách
        # megapixelů, v němž by čisticí prahy (odvozené od DPI) byly několikrát příliš malé.
        # Takové strany se vykreslí jako běžná knižní stránka dlouhá cca 12 palců.
        delka_palce = max(rect.width, rect.height) / 72.0
        if delka_palce > MAX_ROZUMNA_DELKA_STRANY_PALCE:
            meritko_dpi *= CILOVA_DELKA_NESMYSLNE_STRANY_PALCE / delka_palce
        odhad_pixelu = (rect.width * meritko_dpi) * (rect.height * meritko_dpi)
        if odhad_pixelu > MAX_PIXELU_NA_STRANKU:
            meritko_dpi *= (MAX_PIXELU_NA_STRANKU / odhad_pixelu) ** 0.5

        pix = stranka.get_pixmap(
            matrix=pymupdf.Matrix(meritko_dpi, meritko_dpi), alpha=False
        )
        if pix.width < MIN_ROZMER_STRANKY_PX or pix.height < MIN_ROZMER_STRANKY_PX:
            raise ValueError(
                f"Vyrenderovaný obraz je příliš malý ({pix.width}x{pix.height} px)."
            )

        img_rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
            pix.height, pix.width, 3
        )
        return cv2.cvtColor(img_rgb, cv2.COLOR_RGB2BGR)


def nacti_polozku(typ_zdroje: str, cesta: str, index: int, dpi: int) -> np.ndarray:
    """Jednotné načtení jedné položky seznamu (stránka PDF nebo obrázek).

    Používá export i náhled v GUI, takže oba pracují se stejným vstupem.
    """
    if typ_zdroje == "pdf":
        return vyrenderuj_stranku_pdf(cesta, index, dpi)
    return _nacti_obrazek_bezpecne(cesta, index)


def zapis_jpeg(cesta: str, img: np.ndarray, kvalita: int) -> None:
    """Zapíše JPEG i do cesty s diakritikou (cv2.imwrite to na Windows neumí)."""
    if img is None or img.size == 0:
        raise ValueError("Obrázek určený k uložení je prázdný.")
    uspech, buffer = cv2.imencode(
        ".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), int(kvalita)]
    )
    if not uspech:
        raise OSError(f"Nepodařilo se zakódovat JPEG pro {cesta}")
    try:
        buffer.tofile(cesta)
    except (OSError, ValueError) as exc:
        raise OSError(f"Nepodařilo se zapsat dočasný soubor {cesta}: {exc}") from exc


def _rozbal_obrazkovy_soubor(cesta: Path) -> list[tuple[str, str, int]]:
    """Zjistí počet snímků v obrázku (důležité pro vícestránkové TIFF soubory)."""
    try:
        with Image.open(cesta) as im:
            pocet_snimku = getattr(im, "n_frames", 1)
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Nečitelný obrázek '{cesta.name}': {exc}") from exc
    return [("image", str(cesta), idx) for idx in range(max(1, pocet_snimku))]


def sestav_seznam_vstupu(vstupy: list[str]) -> list[tuple[str, str, int]]:
    """Převede zadané cesty (PDF, jednotlivé obrázky nebo celé složky)
    na jednotný seznam úloh: [(typ_zdroje, cesta, index_v_zdroji), ...].
    """
    polozky: list[tuple[str, str, int]] = []

    for syrova_cesta in vstupy:
        if Path(syrova_cesta).is_symlink():
            raise PermissionError(
                f"Symbolické odkazy nejsou z bezpečnostních důvodů povoleny: {syrova_cesta}"
            )

        cesta = Path(syrova_cesta).resolve()
        if not cesta.exists():
            raise FileNotFoundError(f"Vstupní cesta neexistuje: {cesta}")

        if cesta.is_dir():
            obrazky_ve_slozce = sorted(
                (
                    p
                    for p in cesta.iterdir()
                    if p.is_file()
                    and not p.is_symlink()
                    and p.suffix.lower() in PODPOROVANE_OBRAZKY
                ),
                key=_prirozene_razeni_klic,
            )
            if not obrazky_ve_slozce:
                raise ValueError(
                    f"Složka '{cesta}' neobsahuje žádné podporované obrázky "
                    f"({', '.join(sorted(PODPOROVANE_OBRAZKY))})."
                )
            for obr in obrazky_ve_slozce:
                polozky.extend(_rozbal_obrazkovy_soubor(obr))

        elif cesta.is_file():
            ext = cesta.suffix.lower()
            if ext == ".pdf":
                try:
                    with pymupdf.open(str(cesta)) as doc:
                        if doc.is_encrypted:
                            raise PermissionError(
                                f"PDF '{cesta}' je zašifrované heslem."
                            )
                        for idx in range(len(doc)):
                            polozky.append(("pdf", str(cesta), idx))
                except (pymupdf.FileDataError, RuntimeError) as exc:
                    raise ValueError(
                        f"Soubor '{cesta}' není platné PDF: {exc}"
                    ) from exc
            elif ext in PODPOROVANE_OBRAZKY:
                polozky.extend(_rozbal_obrazkovy_soubor(cesta))
            else:
                raise ValueError(
                    f"Nepodporovaný formát souboru '{cesta.name}'. "
                    f"Povolené: .pdf, {', '.join(sorted(PODPOROVANE_OBRAZKY))}"
                )

    if not polozky:
        raise ValueError("Nebyly nalezeny žádné stránky ani obrázky ke zpracování.")
    return polozky


# ==============================================================================
# 6b. PŘÍPRAVA LISTŮ: OTOČENÍ, OŘEZ OKRAJŮ SKENERU, DĚLENÍ, RETUŠ, MINIATURY
# ==============================================================================
def otoc_obrazek(img_bgr: np.ndarray, uhel: int) -> np.ndarray:
    """Otočí obrázek po násobcích 90° (ve směru hodinových ručiček)."""
    uhel = int(uhel) % 360
    if uhel == 90:
        return cv2.rotate(img_bgr, cv2.ROTATE_90_CLOCKWISE)
    if uhel == 180:
        return cv2.rotate(img_bgr, cv2.ROTATE_180)
    if uhel == 270:
        return cv2.rotate(img_bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img_bgr


def orizni_cerne_okraje(
    img_bgr: np.ndarray, odsazeni: float = 0.004, min_podil_papiru: float = 0.5
) -> np.ndarray:
    """Odřízne tmavý okraj skeneru kolem papíru.

    Ořez se provede jen tehdy, když je aspoň jedna strana snímku skutečně tmavá
    a nalezený papír zabírá alespoň min_podil_papiru plochy; jinak se vrátí
    původní obrázek (stránka bez černého okraje se tedy nikdy neořízne).
    """
    vyska, sirka = img_bgr.shape[:2]
    if min(vyska, sirka) < 64:
        return img_bgr

    zmenseni = min(1.0, 800.0 / max(vyska, sirka))
    sede = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    if zmenseni < 1.0:
        mala = cv2.resize(sede, None, fx=zmenseni, fy=zmenseni, interpolation=cv2.INTER_AREA)
    else:
        mala = sede.copy()
    mala = cv2.GaussianBlur(mala, (5, 5), 0)
    mv, ms = mala.shape

    prah, binarni = cv2.threshold(mala, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    pas = max(2, int(0.02 * min(mv, ms)))
    strany = (mala[:pas], mala[-pas:], mala[:, :pas], mala[:, -pas:])
    limit_tmavosti = min(prah, 90)
    if not any(np.median(p) < limit_tmavosti for p in strany):
        return img_bgr  # žádný černý okraj

    k = max(5, int(0.03 * max(mv, ms)))
    zavreno = cv2.morphologyEx(
        binarni, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
    )
    kontury, _ = cv2.findContours(zavreno, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not kontury:
        return img_bgr
    x, y, w, h = cv2.boundingRect(max(kontury, key=cv2.contourArea))
    if w * h < min_podil_papiru * mv * ms:
        return img_bgr

    # Utáhnout hranice dovnitř, dokud okrajová řada není převážně světlá
    # (odstraní zbytky tmavého okraje a stíny u nakloněného papíru)
    x0, y0, x1, y1 = x, y, x + w, y + h
    max_posun = int(0.05 * max(mv, ms))
    for _ in range(max_posun):
        if y1 - y0 > 20 and np.mean(binarni[y0, x0:x1] > 0) < 0.9:
            y0 += 1
        else:
            break
    for _ in range(max_posun):
        if y1 - y0 > 20 and np.mean(binarni[y1 - 1, x0:x1] > 0) < 0.9:
            y1 -= 1
        else:
            break
    for _ in range(max_posun):
        if x1 - x0 > 20 and np.mean(binarni[y0:y1, x0] > 0) < 0.9:
            x0 += 1
        else:
            break
    for _ in range(max_posun):
        if x1 - x0 > 20 and np.mean(binarni[y0:y1, x1 - 1] > 0) < 0.9:
            x1 -= 1
        else:
            break

    faktor = 1.0 / zmenseni
    pad = int(round(odsazeni * max(vyska, sirka)))
    # zaokrouhlení vždy dovnitř, aby nezůstal pruh černého okraje
    X0 = max(0, int(math.ceil(x0 * faktor)) + pad)
    Y0 = max(0, int(math.ceil(y0 * faktor)) + pad)
    X1 = min(sirka, int(math.floor(x1 * faktor)) - pad)
    Y1 = min(vyska, int(math.floor(y1 * faktor)) - pad)
    if (X1 - X0) < 0.5 * sirka or (Y1 - Y0) < 0.5 * vyska:
        return img_bgr
    return img_bgr[Y0:Y1, X0:X1]


# ==============================================================================
# 4b. GEOMETRIE: BÍLÉ OKRAJE, PERSPEKTIVA A ZAKŘIVENÉ ŘÁDKY (FOTOGRAFOVANÉ STRANY)
# ==============================================================================
# ---------------------------------------------------------------- bílé okraje
def odstran_bile_okraje(img_bgr, max_podil=0.04):
    """Ořízne čistě bílé pruhy při okrajích (okraj skeneru / vyplnění při renderu)."""
    h, w = img_bgr.shape[:2]
    minc = img_bgr.min(axis=2)
    bile = minc >= 250
    radky = bile.mean(axis=1)
    sloupce = bile.mean(axis=0)

    def kolik(prof, limit):
        n = 0
        while n < limit and prof[n] >= 0.97:
            n += 1
        return n

    lim_h, lim_w = int(h * max_podil), int(w * max_podil)
    strany = {
        "n": kolik(radky, lim_h), "d": kolik(radky[::-1], lim_h),
        "l": kolik(sloupce, lim_w), "p": kolik(sloupce[::-1], lim_w),
    }

    def kontrast_ok(strana, n):
        if n == 0:
            return 0
        sirka = 40
        if strana == "n":
            pruh, dal = minc[:n], minc[n + 3:n + 3 + sirka]
        elif strana == "d":
            pruh, dal = minc[h - n:], minc[max(0, h - n - 3 - sirka):h - n - 3]
        elif strana == "l":
            pruh, dal = minc[:, :n], minc[:, n + 3:n + 3 + sirka]
        else:
            pruh, dal = minc[:, w - n:], minc[:, max(0, w - n - 3 - sirka):w - n - 3]
        if dal.size == 0 or float(pruh.mean()) - float(dal.mean()) < 8.0:
            return 0
        return n + 2  # bezpečnostní rezerva kvůli vyhlazené hraně

    n_, d_, l_, p_ = (kontrast_ok(k, v) for k, v in strany.items())
    if not (n_ or d_ or l_ or p_):
        return img_bgr
    return img_bgr[n_:h - d_, l_:w - p_]


# --------------------------------------------------------- perspektiva (rohy listu)
def _seradit_rohy(pts):
    pts = np.asarray(pts, np.float32).reshape(4, 2)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).ravel()
    poradi = (np.argmin(s), np.argmin(d), np.argmax(s), np.argmax(d))
    return np.array([pts[i] for i in poradi], np.float32)


def najdi_rohy_listu(img_bgr):
    """Najde čtyři rohy listu podle viditelného tmavšího pozadí kolem něj; jinak None.

    Hledá se pozadí (výrazně tmavší než papír a souvislé s okrajem snímku), ne list
    samotný, takže tmavé fotografie či pruhy uvnitř listu nemohou rohy zkreslit.
    Když kolem listu žádné pozadí není (list vyplňuje snímek), vrací None.
    """
    h, w = img_bgr.shape[:2]
    s = 700.0 / max(h, w)
    sm = cv2.resize(img_bgr, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    jas = cv2.GaussianBlur(cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY), (7, 7), 0)
    papir = float(np.percentile(jas, 70))
    fon = (jas < papir - 45).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(fon, connectivity=8)
    hh, ww = fon.shape
    okrajove = np.zeros(n, bool)
    for i in range(1, n):
        x, y, bw_, bh_, _ = st[i]
        if x == 0 or y == 0 or x + bw_ >= ww or y + bh_ >= hh:
            okrajove[i] = True
    # jen dostatečně velké souvislé pozadí
    okrajove &= st[:, cv2.CC_STAT_AREA] >= 0.004 * hh * ww
    okrajove[0] = False
    fon_okraj = okrajove[lab]
    if fon_okraj.mean() < 0.03:
        return None
    stranka = (~fon_okraj).astype(np.uint8)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    stranka = cv2.morphologyEx(stranka, cv2.MORPH_OPEN, k)
    kont, _ = cv2.findContours(stranka, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not kont:
        return None
    c = max(kont, key=cv2.contourArea)
    if cv2.contourArea(c) < 0.35 * hh * ww:
        return None
    hull = cv2.convexHull(c)
    peri = cv2.arcLength(hull, True)
    aprox = None
    for eps in (0.01, 0.02, 0.03, 0.045, 0.06):
        kandidat = cv2.approxPolyDP(hull, eps * peri, True)
        if len(kandidat) == 4:
            aprox = kandidat
            break
    if aprox is None:
        return None
    rohy = _seradit_rohy(aprox) / s
    if cv2.contourArea(rohy.reshape(-1, 1, 2)) < 0.35 * h * w:
        return None
    # všechny rohy musí být uvnitř snímku; list oříznutý okrajem snímku se neopravuje
    rez = 0.012 * max(h, w)
    if np.any(rohy[:, 0] < rez) or np.any(rohy[:, 0] > w - 1 - rez) \
            or np.any(rohy[:, 1] < rez) or np.any(rohy[:, 1] > h - 1 - rez):
        return None
    return rohy


def narovnej_podle_rohu(img_bgr, rohy_norm):
    """Vyřízne a narovná list podle čtyř ručně zadaných rohů (souřadnice 0–1 vůči snímku).

    Pořadí kliknutí nehraje roli, rohy se seřadí. Při nesmyslném čtyřúhelníku
    (téměř nulová plocha, protnuté strany) vrací vstup beze změny.
    """
    h, w = img_bgr.shape[:2]
    try:
        rohy = np.array([[float(x) * (w - 1), float(y) * (h - 1)] for x, y in rohy_norm],
                        np.float32)
    except (TypeError, ValueError):
        return img_bgr
    if rohy.shape != (4, 2) or not np.all(np.isfinite(rohy)):
        return img_bgr
    rohy = _seradit_rohy(rohy)
    if abs(cv2.contourArea(rohy.reshape(-1, 1, 2))) < 0.02 * w * h \
            or not cv2.isContourConvex(rohy.reshape(-1, 1, 2).astype(np.float32)):
        return img_bgr
    sirka = int(round(max(np.linalg.norm(rohy[1] - rohy[0]), np.linalg.norm(rohy[2] - rohy[3]))))
    vyska = int(round(max(np.linalg.norm(rohy[3] - rohy[0]), np.linalg.norm(rohy[2] - rohy[1]))))
    if sirka < MIN_ROZMER_STRANKY_PX or vyska < MIN_ROZMER_STRANKY_PX:
        return img_bgr
    if sirka * vyska > MAX_PIXELU_NA_STRANKU:
        k = (MAX_PIXELU_NA_STRANKU / float(sirka * vyska)) ** 0.5
        sirka, vyska = max(1, int(sirka * k)), max(1, int(vyska * k))
    cil = np.array([[0, 0], [sirka - 1, 0], [sirka - 1, vyska - 1], [0, vyska - 1]], np.float32)
    m = cv2.getPerspectiveTransform(rohy, cil)
    return cv2.warpPerspective(img_bgr, m, (sirka, vyska), flags=cv2.INTER_CUBIC,
                               borderMode=cv2.BORDER_REPLICATE)


def narovnej_perspektivu(img_bgr, min_odchylka=0.012):
    """Narovná list vyfocený pod úhlem do obdélníku; bez jasných rohů vrací vstup."""
    h, w = img_bgr.shape[:2]
    rohy = najdi_rohy_listu(img_bgr)
    if rohy is None:
        return img_bgr, False
    cil_rohy = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], np.float32)
    uhlopricka = float(np.hypot(h, w))
    if float(np.max(np.linalg.norm(rohy - cil_rohy, axis=1))) < min_odchylka * uhlopricka:
        return img_bgr, False  # list už zabírá celý snímek
    # trochu dovnitř (stín a zvlněný okraj listu)
    stred = rohy.mean(axis=0)
    rohy = stred + (rohy - stred) * 0.994
    sirka = int(round(max(np.linalg.norm(rohy[1] - rohy[0]), np.linalg.norm(rohy[2] - rohy[3]))))
    vyska = int(round(max(np.linalg.norm(rohy[3] - rohy[0]), np.linalg.norm(rohy[2] - rohy[1]))))
    if sirka < 0.3 * w or vyska < 0.3 * h:
        return img_bgr, False
    cil = np.array([[0, 0], [sirka - 1, 0], [sirka - 1, vyska - 1], [0, vyska - 1]], np.float32)
    m = cv2.getPerspectiveTransform(rohy, cil)
    out = cv2.warpPerspective(img_bgr, m, (sirka, vyska), flags=cv2.INTER_CUBIC,
                              borderMode=cv2.BORDER_REPLICATE)
    return out, True


# ---------------------------------------------------- narovnání zakřivených řádků
def _text_ink(g_small):
    bw = cv2.adaptiveThreshold(g_small, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                               cv2.THRESH_BINARY_INV, 31, 12)
    n, lab, st, _ = cv2.connectedComponentsWithStats(bw, connectivity=8)
    if n <= 1:
        return None
    vyska = st[1:, cv2.CC_STAT_HEIGHT]
    sirka = st[1:, cv2.CC_STAT_WIDTH]
    plocha = st[1:, cv2.CC_STAT_AREA]
    ok = plocha >= 3
    if int(ok.sum()) < 80:
        return None
    hm = float(np.median(vyska[ok]))
    drz = ok & (vyska <= 2.5 * hm + 2) & (sirka <= 15 * hm + 4)
    maska = np.zeros(n, bool)
    maska[1:] = drz
    ink = maska[lab].astype(np.float32)
    if ink.sum() < 0.002 * ink.size * 0.5:
        return None
    return ink


def _roztec_radku(profil):
    p = profil - profil.mean()
    if float(np.abs(p).sum()) == 0:
        return None
    ac = np.correlate(p, p, mode="full")[len(p) - 1:]
    ac /= ac[0] + 1e-9
    lo, hi = 8, min(120, len(ac) // 3)
    if hi <= lo + 2:
        return None
    seg = ac[lo:hi]
    k = int(np.argmax(seg)) + lo
    return k if ac[k] > 0.15 else None


def _ostrost(profil):
    return float(np.std(profil) / (np.mean(profil) + 1e-9))


def _ink_ploch(g_small):
    """Mapa velkých tmavších ploch (fotografie na obrazových tabulích); jejich hrany a
    mezery mezi nimi nahrazují řádky textu, kterých tam bývá jen pár."""
    okoli = cv2.dilate(g_small, cv2.getStructuringElement(cv2.MORPH_RECT, (41, 41)))
    okoli = cv2.GaussianBlur(okoli, (0, 0), 15)
    ink = (g_small.astype(np.float32) < okoli.astype(np.float32) - 25).astype(np.uint8)
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))  # bez textu
    if float(ink.mean()) < 0.08:
        return None
    return ink.astype(np.float32)


def mapy_pro_narovnani(img_bgr, sirka_mapy=1000):
    """Zmenšené mapy, podle kterých se odhaduje zakřivení: text a velké plochy."""
    s = sirka_mapy / float(img_bgr.shape[1])
    g = cv2.cvtColor(cv2.resize(img_bgr, None, fx=s, fy=s, interpolation=cv2.INTER_AREA),
                     cv2.COLOR_BGR2GRAY)
    return {"s": s, "text": _text_ink(g), "plochy": _ink_ploch(g)}


def odhadni_pole_zakriveni(img_bgr, sirka_mapy=1000, pocet_pruhu=24, rezim="text", mapy=None):
    """Odhad posunu (t) a změny měřítka (a) řádků ve sloupcích; None, když není z čeho."""
    mapy = mapy or mapy_pro_narovnani(img_bgr, sirka_mapy)
    s = mapy["s"]
    ink = mapy[rezim]
    if ink is None:
        return None
    hs, ws = ink.shape
    if rezim == "text":
        celkovy = ink.sum(axis=1)
        pitch = _roztec_radku(cv2.GaussianBlur(celkovy.reshape(-1, 1), (1, 0), 1.2).ravel())
        if pitch is None:
            return None
    else:
        pitch = 20  # okno hledání posunu pro hrany fotografií (v bodech zmenšené mapy)
    hranice = np.linspace(0, ws, pocet_pruhu + 1).astype(int)
    stredy = (hranice[:-1] + hranice[1:]) / 2.0
    profily, energie = [], []
    for i in range(pocet_pruhu):
        p = ink[:, hranice[i]:hranice[i + 1]].sum(axis=1)
        p = p.reshape(-1, 1).astype(np.float32)
        p = cv2.GaussianBlur(p, (0, 0), sigmaX=0.1, sigmaY=1.3).ravel()
        profily.append(p)
        energie.append(float(p.sum()))
    energie = np.array(energie)
    if energie.max() <= 0:
        return None
    platne = energie >= 0.25 * energie.max()
    if platne.sum() < 6:
        return None
    # referenční pruh: nejsilnější uprostřed
    stred_idx = np.arange(pocet_pruhu)
    vaha_stredu = 1.0 - np.abs(stred_idx - (pocet_pruhu - 1) / 2.0) / pocet_pruhu
    r = int(np.argmax(np.where(platne, energie * vaha_stredu, -1)))
    yc = hs / 2.0
    y = np.arange(hs, dtype=np.float32)
    pref = profily[r]

    def skore(p_i, a, t):
        yr = a * (y - yc) + yc + t
        q = np.interp(yr, y, pref, left=0, right=0)
        platny = (yr >= 0) & (yr <= hs - 1)
        if platny.sum() < hs * 0.5:
            return -1.0
        u, v = p_i[platny], q[platny]
        u = u - u.mean()
        v = v - v.mean()
        d = float(np.sqrt((u * u).sum() * (v * v).sum()))
        return float((u * v).sum() / d) if d > 0 else -1.0

    a_t = {r: (1.0, 0.0)}
    kvalita = {r: 1.0}

    def sleduj(poradi):
        predchozi = r
        for i in poradi:
            if not platne[i]:
                continue
            a0, t0 = a_t[predchozi]
            vzdal = max(1, abs(i - predchozi))
            wt = min(0.48 * pitch * vzdal, 0.48 * pitch * 2)
            nejlepsi = (-2.0, a0, t0)
            for da in np.linspace(-0.006, 0.006, 7) * vzdal:
                a = a0 + da
                if not 0.93 <= a <= 1.07:
                    continue
                for dt in np.linspace(-wt, wt, int(2 * wt) * 2 + 1):
                    sc = skore(profily[i], a, t0 + dt) - 0.002 * abs(dt) / max(pitch, 1)
                    if sc > nejlepsi[0]:
                        nejlepsi = (sc, a, t0 + dt)
            a_t[i] = (nejlepsi[1], nejlepsi[2])
            kvalita[i] = nejlepsi[0]
            predchozi = i

    sleduj(range(r + 1, pocet_pruhu))
    sleduj(range(r - 1, -1, -1))
    idx = sorted(a_t)
    if len(idx) < 6:
        return None
    xs = stredy[idx]
    A = np.array([a_t[i][0] for i in idx])
    T = np.array([a_t[i][1] for i in idx])
    vahy = np.array([max(kvalita[i], 0.05) * energie[i] for i in idx])
    vahy = np.sqrt(vahy / vahy.max())
    stupen = 3
    xn = (xs - ws / 2.0) / (ws / 2.0)
    ca = np.polyfit(xn, A, 2, w=vahy)
    ct = np.polyfit(xn, T, stupen, w=vahy)
    return {"s": s, "ws": ws, "hs": hs, "yc": yc, "ca": ca, "ct": ct, "ink": ink,
            "ref": r, "pitch": pitch, "kvalita": float(np.mean([kvalita[i] for i in idx]))}


def _mapa_y(pole, xs_plne, vyska_plna):
    """Pro sloupce xs_plne (plné rozlišení) vrátí zdrojové y pro každý výstupní řádek."""
    s = pole["s"]
    xn = (xs_plne * s - pole["ws"] / 2.0) / (pole["ws"] / 2.0)
    a = np.polyval(pole["ca"], xn).astype(np.float32)
    t = (np.polyval(pole["ct"], xn) / s).astype(np.float32)  # posun v plných pixelech
    yc = vyska_plna / 2.0
    yo = np.arange(vyska_plna, dtype=np.float32)[:, None]
    return (yo - yc - t[None, :]) / a[None, :] + yc


def _zlepseni_po_narovnani(pole, ink=None):
    """Poměr ostrosti řádkového profilu mapy po a před narovnáním (>1 = lepší)."""
    ink = pole["ink"] if ink is None else ink
    hs, ws = ink.shape
    xs_s = (np.arange(ws, dtype=np.float32) + 0.5) / pole["s"]
    my_s = _mapa_y(pole, xs_s, int(round(hs / pole["s"]))) * pole["s"]
    my_s = cv2.resize(my_s, (ws, hs), interpolation=cv2.INTER_LINEAR)
    mx_s = np.tile(np.arange(ws, dtype=np.float32), (hs, 1))
    po = cv2.remap(ink, mx_s, my_s.astype(np.float32), cv2.INTER_LINEAR,
                   borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    return _ostrost(po.sum(axis=1)) / max(_ostrost(ink.sum(axis=1)), 1e-9)


def narovnej_zakrivene_radky(img_bgr, min_amplituda=0.004, min_zlepseni=1.05):
    """Narovná řádky textu a hrany fotografií zvlněné prohnutím u vazby či fotografováním
    pod úhlem. Odhad se zkouší z textu i z velkých ploch a použije se ten, po kterém jsou
    řádky (text i hrany ploch) ostřejší; pomůže to na obrazových tabulích s pár řádky."""
    h, w = img_bgr.shape[:2]
    mapy = mapy_pro_narovnani(img_bgr)
    info = None
    nejlepsi = None
    for rezim in ("text", "plochy"):
        pole = odhadni_pole_zakriveni(img_bgr, rezim=rezim, mapy=mapy)
        if pole is None:
            continue
        xs = np.arange(w, dtype=np.float32)
        my = _mapa_y(pole, xs[::max(1, w // 200)], h)
        yo = np.arange(h, dtype=np.float32)[:, None]
        amplituda = float(np.max(np.abs(my - yo))) / h  # největší posun vůči výšce strany
        if amplituda < min_amplituda:
            info = info or {"amplituda": amplituda, "pouzito": False}
            continue
        vlastni = _zlepseni_po_narovnani(pole)
        if vlastni < 1.0:  # narovnání by řádky zhoršilo
            info = {"amplituda": amplituda, "zlepseni": vlastni, "pouzito": False}
            continue
        skore = vlastni  # celkové zlepšení na všech mapách (text i plochy)
        for druha in ("text", "plochy"):
            if druha != rezim and mapy[druha] is not None:
                skore *= max(_zlepseni_po_narovnani(pole, mapy[druha]), 0.9)
        if skore < min_zlepseni:
            info = {"amplituda": amplituda, "zlepseni": skore, "pouzito": False}
            continue
        if nejlepsi is None or skore > nejlepsi[0]:
            nejlepsi = (skore, pole, rezim, amplituda, skore)
    if nejlepsi is None:
        return img_bgr, info
    _, pole, rezim, amplituda, zlepseni = nejlepsi
    out = np.empty_like(img_bgr)
    krok = 256
    for x0 in range(0, w, krok):
        x1 = min(w, x0 + krok)
        cols = np.arange(x0, x1, dtype=np.float32)
        my = _mapa_y(pole, cols, h)
        mx = np.tile(cols, (h, 1))
        out[:, x0:x1] = cv2.remap(img_bgr, mx, my.astype(np.float32), cv2.INTER_CUBIC,
                                  borderMode=cv2.BORDER_REPLICATE)
    return out, {"amplituda": amplituda, "zlepseni": zlepseni, "pouzito": True, "rezim": rezim}


def priprav_listy(
    img_bgr: np.ndarray,
    rozdelovat: bool = True,
    orez_okraju: bool = False,
    otocit: int = 0,
    narovnat: bool = False,
    rohy: list | None = None,
) -> list[tuple[str, np.ndarray]]:
    """Otočí, oříznutí okrajů a případně rozdělí sken na jednotlivé listy.

    Použití ve stejném pořadí v exportu i v náhledu, aby si odpovídaly.
    rohy: čtyři rohy listu [[x, y], ...] (0–1 vůči otočenému snímku), zadané ručně.
    narovnat: u fotografovaných stran narovná perspektivu (rohy listu) a po rozdělení
    i zakřivené či natočené řádky (prohnutí u vazby).
    """
    img = otoc_obrazek(img_bgr, otocit)
    # ručně zadané rohy listu mají přednost před automatikou
    img = narovnej_podle_rohu(img, rohy) if rohy else odstran_bile_okraje(img)
    if narovnat and not rohy:
        try:
            img, _ = narovnej_perspektivu(img)
        except (cv2.error, ValueError, MemoryError):  # nosec B110
            pass  # bez narovnání je lepší než chyba celé stránky
    if orez_okraju:
        img = orizni_cerne_okraje(img)
    listy = rozdel_dvoustranu(img) if rozdelovat else [("single", img)]
    if narovnat:
        narovnane = []
        for oznaceni, list_bgr in listy:
            try:
                list_bgr, _ = narovnej_zakrivene_radky(list_bgr)
            except (cv2.error, ValueError, MemoryError):  # nosec B110 - ponechat bez narovnání
                pass
            narovnane.append((oznaceni, list_bgr))
        listy = narovnane
    return listy


def aplikuj_retus(img_bgr: np.ndarray, tahy: list[dict]) -> np.ndarray:
    """Vyplní tahy štětce okolní strukturou papíru (cv2.inpaint).

    Tah: {"r": poloměr jako podíl šířky, "body": [[x, y], ...]}, kde x a y jsou
    souřadnice v rozmezí 0–1 vůči šířce/výšce výsledného listu, takže retuš
    nezávisí na rozlišení.
    """
    if not tahy:
        return img_bgr
    vyska, sirka = img_bgr.shape[:2]
    maska = np.zeros((vyska, sirka), np.uint8)
    for tah in tahy:
        r = max(1, int(round(float(tah["r"]) * sirka)))
        body = [
            (int(round(float(x) * sirka)), int(round(float(y) * vyska)))
            for x, y in tah["body"]
        ]
        if not body:
            continue
        if len(body) > 1:
            cv2.polylines(maska, [np.array(body, np.int32)], False, 255, thickness=2 * r)
        for bod in body:  # zaoblené konce a spoje
            cv2.circle(maska, bod, r, 255, -1)

    jadro = max(3, int(round(0.002 * sirka)) | 1)
    maska = cv2.dilate(maska, np.ones((jadro, jadro), np.uint8))
    ys, xs = np.nonzero(maska)
    if len(xs) == 0:
        return img_bgr

    # Inpaint jen v okolí masky (celá stránka by byla zbytečně pomalá)
    pad = max(10, int(0.01 * sirka))
    x0, x1 = max(0, xs.min() - pad), min(sirka, xs.max() + 1 + pad)
    y0, y1 = max(0, ys.min() - pad), min(vyska, ys.max() + 1 + pad)
    vyrez = np.ascontiguousarray(img_bgr[y0:y1, x0:x1])
    vysledek = img_bgr.copy()
    polomer = max(3, int(round(0.004 * sirka)))
    vysledek[y0:y1, x0:x1] = cv2.inpaint(
        vyrez, np.ascontiguousarray(maska[y0:y1, x0:x1]), polomer, cv2.INPAINT_TELEA
    )
    return vysledek


def zpracuj_list(
    list_bgr: np.ndarray,
    dpi_cisteni: float | None,
    parametry_cisteni: dict,
    vyjimka: dict | None = None,
    cislo_listu: int = 0,
) -> tuple[np.ndarray, dict | None]:
    """Vyčistí jeden list (nebo ho nechá původní podle výjimky) a aplikuje retuš.

    Vrací (výsledek_bgr, statistiky); statistiky jsou None u listu bez čištění.
    """
    vyjimka = vyjimka or {}
    if vyjimka.get("original"):
        vysledek, statistiky = list_bgr, None
    else:
        parametry = dict(parametry_cisteni)
        if vyjimka.get("puvodni_ilustrace"):
            parametry["puvodni_ilustrace"] = True
        vysledek, statistiky = vycisti_stranku_komplet(
            list_bgr, dpi=dpi_cisteni, **parametry
        )
    tahy = (vyjimka.get("retus") or {}).get(str(cislo_listu))
    if tahy:
        vysledek = aplikuj_retus(vysledek, tahy)
    return vysledek, statistiky


def nacti_miniaturu(
    typ_zdroje: str, cesta: str, index: int, max_strana: int = 160
) -> np.ndarray:
    """Rychlá miniatura stránky pro seznam (PDF se renderuje v nízkém rozlišení)."""
    if typ_zdroje == "pdf":
        with pymupdf.open(cesta) as doc:
            stranka = doc.load_page(index)
            rect = stranka.rect
            zoom = max_strana / max(rect.width, rect.height, 1.0)
            pix = stranka.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            img_rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                pix.height, pix.width, 3
            )
            return cv2.cvtColor(img_rgb, cv2.COLOR_RGB2BGR)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(cesta) as im:
            sirka_im, vyska_im = im.size
            if sirka_im * vyska_im > MAX_PIXELU_NACTENI:
                raise ValueError("Obrázek je příliš velký pro vytvoření miniatury.")
            if getattr(im, "n_frames", 1) > 1:
                im.seek(index)
            try:
                im.draft("RGB", (max_strana * 2, max_strana * 2))  # rychlé u JPEG
            except (ValueError, OSError):  # nosec B110
                pass  # draft je jen urychlení; bez něj se načte plné rozlišení
            im = ImageOps.exif_transpose(im)
            if im.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I", "F"):
                im = Image.fromarray(
                    (np.asarray(im).astype(np.float64)
                     / (257.0 if im.mode.startswith("I;16") else 1.0))
                    .clip(0, 255)
                    .astype(np.uint8)
                )
            im.thumbnail((max_strana, max_strana))
            return _pil_na_bgr(im)


# ==============================================================================
# 6c. PARALELNÍ ZPRACOVÁNÍ
# ==============================================================================
def _ocisti_zpravu(zprava: str, *cesty: str) -> str:
    """Nahradí v textu chyby celé cesty jen názvem souboru (neprozradí adresáře)."""
    for cesta in cesty:
        if not cesta:
            continue
        p = Path(cesta)
        varianty = {str(cesta), str(p)}
        try:
            varianty.add(str(p.resolve()))
        except OSError:  # nosec B110 - cesta nejde přeložit, použije se jen původní tvar
            pass
        for varianta in sorted(varianty, key=len, reverse=True):
            zprava = zprava.replace(varianta, p.name)
    return zprava


def _inicializuj_worker():
    """Zakáže vnitřní vlákna OpenCV v podprocesech."""
    cv2.setNumThreads(0)


# Chyby, které worker očekává (poškozený vstup, nedostatek paměti, chyba OpenCV/PyMuPDF).
# Programátorské chyby (TypeError, KeyError, AttributeError...) se záměrně nezachytávají,
# aby nebyly zamaskovány jako "selhání stránky".
_OCEKAVANE_CHYBY = (
    OSError,
    ValueError,
    RuntimeError,
    MemoryError,
    cv2.error,
    pymupdf.FileDataError,
    Image.DecompressionBombError,
)


def _zpracuj_jednu_polozku(
    uloha: tuple,
) -> tuple[int, list[str], int, str | None]:
    """Univerzální worker: zpracuje buď 1 stránku z PDF, nebo 1 obrazový snímek."""
    (
        poradove_cislo,
        typ_zdroje,  # "pdf" nebo "image"
        cesta_zdroje,
        index_v_zdroji,  # číslo stránky v PDF nebo index snímku v TIFF
        docasny_adresar,
        dpi,
        parametry_cisteni,
        kvalita_jpeg,
        rozdelovat_dvoustrany,
        orez_okraju,
        narovnat_foto,
        vyjimka,  # výjimky pro tuto stránku (nedelit, original, puvodni_ilustrace, otocit, retus)
    ) = uloha

    vyjimka = vyjimka or {}
    cernobile = not parametry_cisteni.get("zachovat_barvy", True) and not vyjimka.get(
        "original"
    )
    dpi_cisteni = dpi_pro_cisteni(typ_zdroje, dpi)
    img_bgr = None
    listy: list = []
    vystupni_cesty: list[str] = []
    try:
        img_bgr = nacti_polozku(typ_zdroje, cesta_zdroje, index_v_zdroji, dpi)

        listy = priprav_listy(
            img_bgr,
            rozdelovat=rozdelovat_dvoustrany and not vyjimka.get("nedelit"),
            orez_okraju=orez_okraju,
            otocit=vyjimka.get("otocit", 0),
            narovnat=narovnat_foto and not vyjimka.get("original"),
            rohy=vyjimka.get("rohy"),
        )
        byla_dvoustrana = 1 if len(listy) > 1 else 0

        for poradi, (oznaceni, list_bgr) in enumerate(listy):
            vycisteno, _ = zpracuj_list(
                list_bgr, dpi_cisteni, parametry_cisteni, vyjimka, poradi
            )
            if cernobile:
                # Skutečný jednokanálový JPEG je výrazně menší než šedý 3kanálový
                vycisteno = cv2.cvtColor(vycisteno, cv2.COLOR_BGR2GRAY)

            vystupni_obrazek = os.path.join(
                docasny_adresar,
                f"strana_{poradove_cislo:05d}_{poradi}_{oznaceni}.jpg",
            )
            zapis_jpeg(vystupni_obrazek, vycisteno, kvalita_jpeg)
            vystupni_cesty.append(vystupni_obrazek)

        return poradove_cislo, vystupni_cesty, byla_dvoustrana, None

    except _OCEKAVANE_CHYBY as exc:
        zprava = _ocisti_zpravu(str(exc), cesta_zdroje, docasny_adresar)
        # Záchranný fallback: pokud selže čištění, ale máme původní rastr,
        # uložíme alespoň ten, aby ve výsledném PDF nechyběla stránka.
        if img_bgr is not None:
            try:
                if len(listy) > 1:
                    # Dvoustrana: už hotové listy se zachovají a zbylé se vloží nečištěné,
                    # takže ve výsledku zůstanou dva listy a ne jedna nerozdělená strana.
                    cesty = list(vystupni_cesty)
                    for poradi in range(len(cesty), len(listy)):
                        oznaceni, list_bgr = listy[poradi]
                        if cernobile:
                            list_bgr = cv2.cvtColor(list_bgr, cv2.COLOR_BGR2GRAY)
                        cesta_listu = os.path.join(
                            docasny_adresar,
                            f"strana_{poradove_cislo:05d}_{poradi}_{oznaceni}_fallback.jpg",
                        )
                        zapis_jpeg(cesta_listu, list_bgr, kvalita_jpeg)
                        cesty.append(cesta_listu)
                    return poradove_cislo, cesty, 1, f"{zprava} (nečištěný list ponechán)"
                zalozni_cesta = os.path.join(
                    docasny_adresar,
                    f"strana_{poradove_cislo:05d}_0_fallback.jpg",
                )
                zalozni_img = otoc_obrazek(img_bgr, vyjimka.get("otocit", 0))
                if cernobile:
                    zalozni_img = cv2.cvtColor(zalozni_img, cv2.COLOR_BGR2GRAY)
                zapis_jpeg(zalozni_cesta, zalozni_img, kvalita_jpeg)
                return poradove_cislo, [zalozni_cesta], 0, f"{zprava} (použit originál)"
            except (OSError, ValueError, MemoryError, cv2.error):  # nosec B110
                pass  # i záložní uložení selhalo; vrátíme původní chybu
        return poradove_cislo, [], 0, zprava


# ==============================================================================
# 6d. SKLÁDÁNÍ PDF (sjednocení formátu, metadata, OCR)
# ==============================================================================
def _norm_cesta(cesta: str) -> str:
    return os.path.normcase(os.path.abspath(cesta))


def najdi_tesseract() -> str | None:
    """Najde Tesseract v PATH, ale nikdy v aktuálním adresáři ani ve složce programu.

    shutil.which() na Windows hledá nejdřív v aktuálním adresáři, takže by
    spustil cizí tesseract.exe, který leží vedle programu. Proto se prochází
    jen absolutní adresáře z PATH (prázdné a relativní záznamy, které znamenají
    "aktuální adresář", se přeskočí). Cestu lze zadat natvrdo proměnnou
    prostředí FOLIO_TESSERACT (absolutní cesta k souboru).
    """
    pozadovana = os.environ.get("FOLIO_TESSERACT", "").strip().strip('"')
    if pozadovana:
        if os.name == "nt" and Path(pozadovana).suffix.lower() != ".exe":
            return None  # nikdy ne .bat/.cmd (spuštění přes cmd.exe)
        if (os.path.isabs(pozadovana) and os.path.isfile(pozadovana)
            and os.access(pozadovana, os.X_OK)):
            return pozadovana
        return None

    zakazane = {_norm_cesta(os.getcwd()), _norm_cesta(str(Path(__file__).resolve().parent))}
    adresare = []
    for zaznam in os.environ.get("PATH", "").split(os.pathsep):
        zaznam = zaznam.strip().strip('"')
        if not zaznam or not os.path.isabs(zaznam) or _norm_cesta(zaznam) in zakazane:
            continue
        adresare.append(zaznam)
    nazvy = ["tesseract.exe", "tesseract"] if os.name == "nt" else ["tesseract"]
    if os.name == "nt":  # výchozí místa instalace, když není v PATH
        for promenna in ("ProgramFiles", "ProgramFiles(x86)"):
            zaklad = os.environ.get(promenna)
            if zaklad:
                adresare.append(os.path.join(zaklad, "Tesseract-OCR"))

    for adresar in adresare:
        for nazev in nazvy:
            kandidat = os.path.join(adresar, nazev)
            if os.path.isfile(kandidat) and os.access(kandidat, os.X_OK):
                return kandidat
    return None


_RE_JAZYKY_OCR = re.compile(r"^[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*$")


def _over_jazyky_ocr(jazyky: str) -> None:
    """Jazyky smí být jen kódy oddělené '+' (např. 'ces+lat'), nikdy volby příkazu."""
    if not isinstance(jazyky, str) or not _RE_JAZYKY_OCR.fullmatch(jazyky):
        raise ValueError(f"Neplatné označení jazyků OCR: {jazyky!r}")


def zjisti_tesseract() -> dict:
    """Zjistí, zda je nainstalovaný Tesseract OCR a které jazyky má k dispozici."""
    cesta = najdi_tesseract()
    if not cesta:
        return {"dostupne": False, "jazyky": [], "cesta": None}
    try:
        vystup = subprocess.run(  # nosec B603 - absolutní cesta z najdi_tesseract, bez shellu
            [cesta, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=20,
            **_bez_okna(),
        )
        radky = (vystup.stdout + "\n" + vystup.stderr).splitlines()
    except (OSError, subprocess.SubprocessError):
        return {"dostupne": False, "jazyky": [], "cesta": None}
    jazyky = sorted(
        {
            r.strip()
            for r in radky
            if re.fullmatch(r"[A-Za-z0-9_]+", r.strip()) and r.strip() != "osd"
        }
    )
    return {"dostupne": bool(jazyky), "jazyky": jazyky, "cesta": cesta}


def _bez_okna() -> dict:
    """Na Windows nespouštět podprocesy s blikajícím oknem konzole."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _percentil(hodnoty: list[float], p: float) -> float:
    if not hodnoty:
        return 0.0
    hodnoty = sorted(hodnoty)
    return hodnoty[int(round(p * (len(hodnoty) - 1)))]


def _rozmery_obrazku(cesta: str) -> tuple[int, int]:
    with Image.open(cesta) as im:
        return im.size


def _cilovy_format_pt(rozmery_px: list[tuple[int, int]], dpi: float) -> tuple[float, float]:
    """Jednotný rozměr stránky (v bodech): 90. percentil šířek a výšek.

    Neovlivní ho jeden velký rozkládací list; ten se do formátu zmenší.
    """
    sirka = _percentil([w for w, _ in rozmery_px], 0.9) / dpi * 72.0
    vyska = _percentil([h for _, h in rozmery_px], 0.9) / dpi * 72.0
    return sirka, vyska


def _vytvor_layout(listy: list[str], dpi: int, sjednotit: bool):
    if not sjednotit:
        return img2pdf.get_fixed_dpi_layout_fun((dpi, dpi))

    cil_w, cil_h = _cilovy_format_pt([_rozmery_obrazku(c) for c in listy], dpi)

    def layout(sirka_px, vyska_px, _ndpi):
        w = sirka_px / dpi * 72.0
        h = vyska_px / dpi * 72.0
        zmenseni = min(1.0, cil_w / w, cil_h / h)  # nikdy nezvětšovat
        return cil_w, cil_h, w * zmenseni, h * zmenseni

    return layout


def _metadata_pro_pdf(metadata: dict | None) -> dict:
    """Přeloží {"nazev", "autor", "rok"} na pole PDF (Title/Author/Subject)."""
    metadata = metadata or {}
    vysledek = {}
    if metadata.get("nazev"):
        vysledek["title"] = str(metadata["nazev"])
    if metadata.get("autor"):
        vysledek["author"] = str(metadata["autor"])
    if metadata.get("rok"):
        vysledek["subject"] = f"Rok vydání: {metadata['rok']}"
    return vysledek


def _zapis_atomicky(vystupni_pdf: str, zapis: Callable) -> None:
    """Zapíše PDF přes dočasný soubor, takže chyba nikdy nepoškodí existující cíl."""
    cil = Path(vystupni_pdf)
    cil.parent.mkdir(parents=True, exist_ok=True)
    fd_temp, temp_cesta = tempfile.mkstemp(
        dir=str(cil.parent), prefix=".tmp_folio_", suffix=".pdf"
    )
    try:
        with os.fdopen(fd_temp, "wb") as f_out:
            zapis(f_out)
        os.replace(temp_cesta, vystupni_pdf)
    except BaseException:  # i Ctrl+C: dočasný soubor nesmí zůstat na disku; vždy se znovu vyhodí
        Path(temp_cesta).unlink(missing_ok=True)
        raise


def _sestav_pdf_img2pdf(listy, vystupni_pdf, dpi, sjednotit, metadata):
    layout = _vytvor_layout(listy, dpi, sjednotit)
    kwargs = _metadata_pro_pdf(metadata)
    kwargs["creator"] = "FolioRestorer"
    kwargs["producer"] = "FolioRestorer (img2pdf)"

    def zapis(f_out):
        # Předáváme cesty (ne načtené bajty), ať v paměti nejsou JPEGy dvakrát.
        f_out.write(img2pdf.convert(listy, layout_fun=layout, **kwargs))

    _zapis_atomicky(vystupni_pdf, zapis)


def _ocr_jedna_strana(
    tesseract: str, jpg: str, zaklad: str, jazyky: str, dpi: int, dpi_layout
) -> tuple[str, str | None]:
    """Vytvoří jednostránkové PDF s neviditelnou textovou vrstvou.

    Při chybě Tesseractu vrátí PDF bez textu (stránka tak v dokumentu nechybí).
    """
    prostredi = dict(os.environ, OMP_THREAD_LIMIT="1")
    try:
        vysledek = subprocess.run(  # nosec B603 - argumenty jako seznam, jazyky ověřeny
            [tesseract, jpg, zaklad, "-l", jazyky, "--dpi", str(dpi), "pdf"],
            capture_output=True,
            text=True,
            timeout=900,
            env=prostredi,
            **_bez_okna(),
        )
        if vysledek.returncode == 0 and os.path.exists(zaklad + ".pdf"):
            return zaklad + ".pdf", None
        chyba = (vysledek.stderr or "").strip().splitlines()[-1:] or ["neznámá chyba"]
        chyba = chyba[0]
    except (OSError, subprocess.SubprocessError) as exc:
        chyba = str(exc)

    with open(zaklad + ".pdf", "wb") as f:
        f.write(img2pdf.convert(jpg, layout_fun=dpi_layout))
    return zaklad + ".pdf", f"OCR se nezdařilo ({chyba})"


def _sestav_pdf_ocr(
    listy: list[str],
    vystupni_pdf: str,
    dpi: int,
    sjednotit: bool,
    metadata: dict | None,
    jazyky: str,
    pocet_jader: int,
    zrusit: threading.Event | None,
    hlas: Callable[[str], None],
    docasny_adresar: str,
) -> list[str]:
    """Složí prohledávatelné PDF: Tesseract na každou stránku, pak spojení přes pypdf."""
    # pypdf je potřeba jen pro OCR, proto se importuje až tady (volitelná závislost)
    from pypdf import PageObject, PdfReader, PdfWriter, Transformation  # noqa: PLC0415

    _over_jazyky_ocr(jazyky)
    tesseract = najdi_tesseract()
    if not tesseract:
        raise RuntimeError("Tesseract OCR není nainstalovaný.")

    dpi_layout = img2pdf.get_fixed_dpi_layout_fun((dpi, dpi))
    varovani: list[str] = []
    pdf_stran: list[str | None] = [None] * len(listy)
    hotovo = 0

    with ThreadPoolExecutor(max_workers=max(1, pocet_jader)) as pool:
        budoucnost = {
            pool.submit(
                _ocr_jedna_strana,
                tesseract,
                jpg,
                os.path.join(docasny_adresar, f"ocr_{i:05d}"),
                jazyky,
                dpi,
                dpi_layout,
            ): i
            for i, jpg in enumerate(listy)
        }
        for fut in as_completed(budoucnost):
            if zrusit is not None and zrusit.is_set():
                for f in budoucnost:
                    f.cancel()
                raise InterruptedError("Zpracování bylo zrušeno uživatelem.")
            i = budoucnost[fut]
            pdf_stran[i], chyba = fut.result()
            if chyba:
                varovani.append(f"OCR, list {i + 1}: {chyba}")
            hotovo += 1
            hlas(f"Rozpoznávám text (OCR): {hotovo} z {len(listy)} stran")

    hlas("Spojuji stránky do výsledného PDF...")
    readery = [PdfReader(p) for p in pdf_stran]
    strany = [r.pages[0] for r in readery]
    writer = PdfWriter()

    if sjednotit:
        rozmery = [(float(s.mediabox.width), float(s.mediabox.height)) for s in strany]
        cil_w = _percentil([w for w, _ in rozmery], 0.9)
        cil_h = _percentil([h for _, h in rozmery], 0.9)
        for strana, (w, h) in zip(strany, rozmery, strict=True):
            zmenseni = min(1.0, cil_w / w, cil_h / h)
            nova = PageObject.create_blank_page(writer, cil_w, cil_h)
            nova.merge_transformed_page(
                strana,
                Transformation()
                .scale(zmenseni, zmenseni)
                .translate((cil_w - w * zmenseni) / 2.0, (cil_h - h * zmenseni) / 2.0),
            )
            writer.add_page(nova)
    else:
        for strana in strany:
            writer.add_page(strana)

    pole = {"/Creator": "FolioRestorer", "/Producer": "FolioRestorer (Tesseract OCR, pypdf)"}
    prevod = {"title": "/Title", "author": "/Author", "subject": "/Subject"}
    for klic, hodnota in _metadata_pro_pdf(metadata).items():
        pole[prevod[klic]] = hodnota
    writer.add_metadata(pole)

    _zapis_atomicky(vystupni_pdf, writer.write)
    return varovani


def zpracuj_vstupy_do_pdf_paralelne(
    vstupni_cesty: list[str],
    vystupni_pdf: str,
    dpi: int = 250,
    pocet_jader: int | None = None,
    kvalita_jpeg: int = 88,
    rozdelovat_dvoustrany: bool = True,
    parametry_cisteni: dict | None = None,
    prubeh: Callable[[int, int, str], None] | None = None,
    zrusit: threading.Event | None = None,
    polozky: list[tuple[str, str, int]] | None = None,
    vyjimky: list[dict] | None = None,
    orez_okraju: bool = False,
    narovnat_foto: bool = False,
    sjednotit_format: bool = False,
    metadata: dict | None = None,
    ocr_jazyky: str | None = None,
) -> dict:
    """Paralelně zpracuje PDF, složku obrázků nebo seznam snímků a uloží výstupní PDF.

    prubeh(aktualni, celkem, zprava) se volá po dokončení každé položky; po
    zpracování všech položek ještě jednou s aktualni == celkem (balení / OCR).
    zrusit: nastavením události se zpracování přeruší (vyhodí InterruptedError).
    polozky: hotový seznam [(typ, cesta, index)] v požadovaném pořadí (jinak se
        sestaví ze vstupni_cesty); vyjimky: seznam výjimek stejné délky.

    Vrací slovník {"stran": int, "varovani": list[str]}.
    """
    start_cas = time.perf_counter()
    parametry_cisteni = parametry_cisteni or {}
    if ocr_jazyky:
        _over_jazyky_ocr(ocr_jazyky)

    def _hlas(aktualni: int, celkem: int, zprava: str):
        if prubeh is not None:
            prubeh(aktualni, celkem, zprava)

    vstupni_polozky = (
        list(polozky) if polozky is not None else sestav_seznam_vstupu(vstupni_cesty)
    )
    if not vstupni_polozky:
        raise ValueError("Nebyly nalezeny žádné stránky ani obrázky ke zpracování.")
    vyjimky = list(vyjimky) if vyjimky is not None else [{} for _ in vstupni_polozky]
    if len(vyjimky) != len(vstupni_polozky):
        raise ValueError("Počet výjimek neodpovídá počtu stránek.")

    celkem_vstupu = len(vstupni_polozky)
    max_workers = max(1, min(pocet_jader or os.cpu_count() or 4, celkem_vstupu))

    print(f"Nalezeno vstupních skenů: {celkem_vstupu}")
    print(
        f"Výpočetní výkon: {max_workers} jader CPU | DPI (pro PDF): {dpi} | "
        f"Dělení dvoustran: {'ZAPNUTO' if rozdelovat_dvoustrany else 'VYPNUTO'}"
    )
    print("-" * 65)
    _hlas(0, celkem_vstupu, f"Spouštím zpracování ({celkem_vstupu} skenů)...")

    varovani: list[str] = []

    def _popis(poradove_cislo: int) -> str:
        typ, cesta, idx = vstupni_polozky[poradove_cislo]
        return f"{Path(cesta).name}, str. {idx + 1}" if typ == "pdf" else Path(cesta).name

    with tempfile.TemporaryDirectory(prefix="foliorestorer_") as docasny_adresar:
        ulohy = [
            (
                i,
                typ_zdroje,
                cesta_zdroje,
                index_v_zdroji,
                docasny_adresar,
                dpi,
                parametry_cisteni,
                kvalita_jpeg,
                rozdelovat_dvoustrany,
                orez_okraju,
                narovnat_foto,
                vyjimky[i],
            )
            for i, (typ_zdroje, cesta_zdroje, index_v_zdroji) in enumerate(
                vstupni_polozky
            )
        ]

        vysledky_po_skenech: list[list[str] | None] = [None] * celkem_vstupu
        dokonceno = 0
        pocet_dvoustran = 0

        with ProcessPoolExecutor(
            max_workers=max_workers, initializer=_inicializuj_worker
        ) as executor:
            futures = {
                executor.submit(_zpracuj_jednu_polozku, u): u[0] for u in ulohy
            }

            for future in as_completed(futures):
                if zrusit is not None and zrusit.is_set():
                    for f in futures:
                        f.cancel()
                    raise InterruptedError("Zpracování bylo zrušeno uživatelem.")

                poradove_cislo, cesty_listu, byla_dvoustrana, chyba = future.result()

                if chyba:
                    text_varovani = f"{_popis(poradove_cislo)}: {chyba}"
                    varovani.append(text_varovani)
                    print(f"[VAROVÁNÍ] {text_varovani}", file=sys.stderr)

                vysledky_po_skenech[poradove_cislo] = cesty_listu
                pocet_dvoustran += byla_dvoustrana
                dokonceno += 1

                _hlas(
                    dokonceno,
                    celkem_vstupu,
                    f"Zpracováno {dokonceno} z {celkem_vstupu} skenů"
                    f" (dvoustran: {pocet_dvoustran})",
                )

                if dokonceno % 20 == 0 or dokonceno == celkem_vstupu:
                    uplynuly_cas = time.perf_counter() - start_cas
                    rychlost = dokonceno / max(uplynuly_cas, 0.001)
                    print(
                        f"Zpracováno: {dokonceno:>4}/{celkem_vstupu} skenů "
                        f"({rychlost:5.1f} skenů/s | dvoustran: {pocet_dvoustran})"
                    )

        vsechny_vystupni_listy = [
            cesta for skupina in vysledky_po_skenech if skupina for cesta in skupina
        ]
        if not vsechny_vystupni_listy:
            raise RuntimeError("Nepodařilo se zpracovat žádný vstupní snímek.")

        if zrusit is not None and zrusit.is_set():
            raise InterruptedError("Zpracování bylo zrušeno uživatelem.")

        print("-" * 65)
        print(
            f"Sestavuji výsledné PDF ({len(vsechny_vystupni_listy)} samostatných stran)..."
        )
        _hlas(
            celkem_vstupu,
            celkem_vstupu,
            f"Sestavuji výsledné PDF ({len(vsechny_vystupni_listy)} stran)...",
        )

        if ocr_jazyky:
            varovani += _sestav_pdf_ocr(
                vsechny_vystupni_listy,
                vystupni_pdf,
                dpi,
                sjednotit_format,
                metadata,
                ocr_jazyky,
                max_workers,
                zrusit,
                lambda zprava: _hlas(celkem_vstupu, celkem_vstupu, zprava),
                docasny_adresar,
            )
        else:
            _sestav_pdf_img2pdf(
                vsechny_vystupni_listy, vystupni_pdf, dpi, sjednotit_format, metadata
            )

    celkovy_cas = time.perf_counter() - start_cas
    velikost_mb = Path(vystupni_pdf).stat().st_size / (1024 * 1024)
    print(
        f"Hotovo za {celkovy_cas:.2f} s | Výstup: {vystupni_pdf} "
        f"({len(vsechny_vystupni_listy)} stran, {velikost_mb:.1f} MB)"
    )
    return {"stran": len(vsechny_vystupni_listy), "varovani": varovani}


# ==============================================================================
# 7. SPUŠTĚNÍ Z PŘÍKAZOVÉ ŘÁDKY (CLI)
# ==============================================================================
def validuj_vystup(vstupy: list[str], vystup: str) -> str:
    """Ověří, že výstupní cesta je bezpečná a nepřepisuje žádný ze vstupních souborů."""
    if os.path.islink(vystup):
        raise PermissionError("Výstupní cesta nesmí být symbolický odkaz (symlink).")

    cesta_vystup = Path(vystup).resolve()
    if cesta_vystup.suffix.lower() != ".pdf":
        raise ValueError("Výstupní soubor musí mít příponu .pdf")

    for v in vstupy:
        if Path(v).resolve() == cesta_vystup:
            raise ValueError("Výstupní soubor nesmí být totožný se vstupním souborem.")

    return str(cesta_vystup)


def main():
    parser = argparse.ArgumentParser(
        description="FolioRestorer - Dávkové čištění a tvorba PDF ze starých tisků "
        "(PDF, složka skenů, JPG/PNG/TIFF)."
    )
    parser.add_argument(
        "vstupy",
        nargs="+",
        help="Jeden nebo více vstupů (cesta k PDF, složce se skeny, nebo seznam obrázků)",
    )
    parser.add_argument(
        "-o",
        "--vystup",
        required=True,
        help="Cesta k výstupnímu PDF souboru (např. -o kniha.pdf)",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=250,
        help="Cílové DPI pro rasterizaci PDF i rozměry stránek z obrázků (72–600, výchozí: 250)",
    )
    parser.add_argument(
        "--odzlouteni",
        type=float,
        default=0.9,
        help="Síla odstranění žlutého nádechu 0.0–1.0 (výchozí: 0.9)",
    )
    parser.add_argument(
        "--bleed",
        type=float,
        default=0.85,
        help="Síla potlačení prosvítání z rubu 0.0–1.0 (výchozí: 0.85)",
    )
    parser.add_argument(
        "--version", action="version", version=f"FolioRestorer {VERZE}"
    )
    parser.add_argument(
        "--ilustrace",
        type=float,
        default=0.4,
        help="Síla šetrného čištění pozadí uvnitř ilustrací 0.0–1.0 (výchozí: 0.4)",
    )
    parser.add_argument(
        "--prah-bleed",
        type=float,
        default=175.0,
        help="Jasový práh pro prosvítání 140–220 (výchozí: 175.0)",
    )
    parser.add_argument(
        "--nerozdelovat-dvoustrany",
        action="store_true",
        help="Vypne automatické dělení širokých skenů na dva samostatné listy",
    )
    parser.add_argument(
        "--bez-deskew",
        action="store_true",
        help="Vypne automatické narovnání náklonu stránek",
    )
    parser.add_argument(
        "--cernobile",
        action="store_true",
        help="Převede výstup do stupňů šedi (menší velikost PDF)",
    )
    parser.add_argument(
        "--orez",
        action="store_true",
        help="Odřízne černé okraje skeneru kolem papíru",
    )
    parser.add_argument(
        "--narovnat",
        action="store_true",
        help="Narovná fotografované strany (perspektiva, prohnutí řádků u vazby)",
    )
    parser.add_argument(
        "--sjednotit",
        action="store_true",
        help="Všechny stránky PDF budou mít stejný rozměr (menší se vycentrují)",
    )
    parser.add_argument(
        "--ocr",
        metavar="JAZYKY",
        default=None,
        help="Přidá neviditelnou textovou vrstvu (Tesseract), např. --ocr ces+deu",
    )
    parser.add_argument("--nazev", default="", help="Název díla do metadat PDF")
    parser.add_argument("--autor", default="", help="Autor do metadat PDF")
    parser.add_argument("--rok", default="", help="Rok vydání do metadat PDF")
    parser.add_argument(
        "--kvalita",
        type=int,
        default=88,
        help="Kvalita JPEG komprese 50–98 (výchozí: 88)",
    )
    parser.add_argument(
        "--jadra",
        type=int,
        default=None,
        help="Počet použitých jader CPU (výchozí: všechna dostupná)",
    )

    args = parser.parse_args()

    try:
        vystup_ok = validuj_vystup(args.vstupy, args.vystup)
        dpi_bezpecne = max(72, min(600, args.dpi))
        kvalita_bezpecna = max(50, min(98, args.kvalita))
        jadra_bezpecna = (
            max(1, min(64, args.jadra)) if args.jadra is not None else None
        )

        if args.ocr:
            info = zjisti_tesseract()
            if not info["dostupne"]:
                raise RuntimeError("Tesseract OCR není nainstalovaný (parametr --ocr).")
            chybi = [j for j in args.ocr.split("+") if j not in info["jazyky"]]
            if chybi:
                raise ValueError(
                    f"Jazyk(y) {', '.join(chybi)} nejsou v Tesseractu k dispozici "
                    f"(nainstalováno: {', '.join(info['jazyky'])})."
                )

        parametry = {
            "sila_odzlouteni": max(0.0, min(1.0, args.odzlouteni)),
            "sila_bleed_through": max(0.0, min(1.0, args.bleed)),
            "prah_bleed_through": max(100.0, min(240.0, args.prah_bleed)),
            "sila_ilustraci": max(0.0, min(1.0, args.ilustrace)),
            "velikost_jadra": 51,
            "cilovy_jas_papiru": 248,
            "meritko_pozadi": 0.25,
            "povolit_deskew": not args.bez_deskew,
            "zachovat_barvy": not args.cernobile,
        }

        zpracuj_vstupy_do_pdf_paralelne(
            vstupni_cesty=args.vstupy,
            vystupni_pdf=vystup_ok,
            dpi=dpi_bezpecne,
            pocet_jader=jadra_bezpecna,
            kvalita_jpeg=kvalita_bezpecna,
            rozdelovat_dvoustrany=not args.nerozdelovat_dvoustrany,
            parametry_cisteni=parametry,
            orez_okraju=args.orez,
            narovnat_foto=args.narovnat,
            sjednotit_format=args.sjednotit,
            metadata={"nazev": args.nazev, "autor": args.autor, "rok": args.rok},
            ocr_jazyky=args.ocr,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[CHYBA]: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    # Povinné pro správné fungování ProcessPoolExecutor v zabaleném PyInstaller souboru
    multiprocessing.freeze_support()
    main()
