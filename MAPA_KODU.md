# MAPA_KODU – co na čem v kódu závisí (číst jako první)

Verze 2.3. Pouze standardní knihovna + PyMuPDF/OpenCV/img2pdf/Pillow/numpy. Žádný build, žádné inline skripty/styly (CSP `'self'`).

## Soubory
| Soubor | Role | Závisí na |
|---|---|---|
| `folio_restorer.py` | Jádro čištění skenů, načítání vstupů, skládání PDF, OCR, CLI (`main`) | cv2, pymupdf, img2pdf, PIL, numpy |
| `server.py` | HTTP server (stdlib), stav stránek, API, export job, karta zlomu (endpointy) | `folio_restorer as fr`, `imposition` |
| `imposition.py` | Knihařský zlom (simulátor skládání, plán, kreslení, náhled, předvolby) | jen pymupdf; **nezávisí** na `folio_restorer` ani `server` |
| `static/index.html` | Obě karty (`#pohled-cisteni`, `#pohled-zlom`), dialog `#dlg`, token v `<meta name="folio-token">` | – |
| `static/app.js` | Karta Čištění (IIFE), `nastaveni()` → JSON pro `/api/preview` a `/api/export` | endpointy v `server.py` |
| `static/zlom.js` | Karta Knihařský zlom (IIFE, vlastní `api`/`post`), `/api/zlom/*`; sdílí jen `<dialog id="dlg">` a stahování přes `/api/export/download` | `imposition.sanitizuj_nastaveni` klíče |
| `static/style.css` | Společné styly (CSS proměnné); sekce „karty a karta zlom“ a „ruční rohy“ na konci | – |

## Tok dat čištění (jedna stránka)
`server.nahled` / `_zpracuj_jednu_polozku` (folio_restorer) →
1. `nacti_polozku` → 2. `priprav_listy(img, rozdelovat, orez_okraju, otocit, narovnat, rohy)`:
   `otoc_obrazek` → `narovnej_podle_rohu` (ruční rohy) NEBO `odstran_bile_okraje` + `narovnej_perspektivu`(→`najdi_rohy_listu`) → `orizni_cerne_okraje` → `rozdel_dvoustranu` → `narovnej_zakrivene_radky`
3. `zpracuj_list(list, dpi, parametry, vyjimka, cislo_listu)`: `original` → beze změny, jinak `vycisti_stranku_komplet(**parametry)` + `aplikuj_retus`.

## `vycisti_stranku_komplet` – pořadí kroků a závislosti
1. `je_deska_nebo_tmava_strana` (param `rozpoznat_desky`) → vrací originál se statistikou `deska`.
2. LAB; `zjisti_okrajove_steny` + `_vymen_za_papir` (param `odstranit_steny`) – stíny/pruhy u okraje → papír.
3. `maska_ilustraci = max(vytvor_masku_ilustraci, vytvor_tonovou_masku)` (+ `_vypada_jako_ilustrace`).
4. `vyjmi_papir_z_ochrany` (globální papír, jen tónovaný) → `vyjmi_lokalni_papir` (lokální papír: nalepené štítky, šedé podklady).
5. `odhadni_pozadi_rychle` → normalizace jasu → `potlac_prosvitani` (chrání tenké tahy přes blackhat, konstanta `KONTRAST_TENKEHO_TAHU`) → `_cerny_bod_textu` + LUT.
6. `vycisti_ilustrace_setrne` / původní ilustrace → složení L,a,b → `srovnej_naklon_bezpecne`.
Pozn.: maska ilustrací se po kroku 4 používá na všechny další kroky; změna masky mění odžloutnutí, pozadí i prosvítání.

## Klíče nastavení (musí se shodovat na 4 místech)
`app.js nastaveni()` → JSON → `server.sestav_nastaveni()` (→ `parametry` pro `vycisti_stranku_komplet`) ; předvolby: `app.js KLICE_PRESETU` ↔ `server.sanitizuj_preset()`.
Přidání volby = upravit: `index.html` (prvek), `app.js` (`nastaveni`, `KLICE_PRESETU`, seznam v `propojOvladani`), `server.py` (`sestav_nastaveni`, `sanitizuj_preset`), `folio_restorer.vycisti_stranku_komplet` (argument).
Aktuální volby: odzlouteni, jas, jadro, bleed, prah, ilustrace, dvoustrany, orez, narovnat, deskew, **desky**, **steny**, cernobile, dpi, kvalita.

## Výjimky stránek (`s["vyjimky"]` v `server.Aplikace.strany`)
`nedelit`, `original`, `puvodni_ilustrace` (příznaky, `PRAVDIVOSTNI_VYJIMKY`), `otocit`, `retus{list:[tahy]}`, **`rohy`** (4× [x,y] 0–1 vůči otočenému snímku; `_rohy_listu` validace; ruší se při změně otočení).
Tok: UI → `POST /api/pages/override` → `nastav_vyjimku`; čtou ji `nahled` a export worker (`_zpracuj_jednu_polozku`) → `priprav_listy(rohy=…)`, `zpracuj_list(vyjimka)`.
Náhled původního snímku pro výběr rohů: `POST /api/preview` s `syrove:true` (vrací `pred`, `rohy`).

## Frontend – karta Čištění (`app.js`)
Stav `stav.strany`; `vykresliSeznam/vykresliNastroje` (tlačítka nad náhledem, vč. `#btn-rohy`); `spustNahled` → `/api/preview`; retuš `propojRetus`; **rohy `propojRohy`** (okno `#rohy-okno`, plátno `#cv-rohy`); export `spustExport` + polling.
Globální `keydown`/`drop` v app.js se vypínají na kartě zlomu (`document.body.dataset.karta === "zlom"`), Esc zavírá okno rohů (`rohyOtevreno`).

## Karta Zlom (backend)
`server.zlom_*` ↔ `imposition`: `spocitej_info`, `nahled_archu`, `generuj`, `vytvor_plan`, `vytvor_rozlozeni` (`_simuluj`), `sanitizuj_nastaveni`, `VESTAVENE_PRESETY_ZLOMU`. Výstup se stahuje přes `/api/export/download?listek=` (sdílený s exportem; `ExportJob.vystup.suffix` určuje .pdf/.zip). Export a zlom se vzájemně blokují (`zlom_bezi`, `spust_export`).
Presety: `presety.json` (čištění) a `zlom_presety.json` (zlom) v `adresar_nastaveni()`.

## Testy/nástroje (mimo projekt)
Lint: `ruff check .` (konfigurace `ruff.toml`; E501 vypnuto jen pro `imposition.py`; zbylá hlášení u `folio_restorer.py` řádek ~27 a S603 existovala už v 2.1).

## Změny v této verzi (2.3)
- Nové: `vyjmi_lokalni_papir`, `zjisti_okrajove_steny`, `je_deska_nebo_tmava_strana`, `_vymen_za_papir`, `narovnej_podle_rohu`; úprava `potlac_prosvitani`, `priprav_listy(+rohy)`, `vycisti_stranku_komplet(+rozpoznat_desky, odstranit_steny)`.
- Server: `_rohy_listu`, `nastav_vyjimku(rohy)`, `nahled(syrove)`, `stav` pole `rohy`, parametry `desky`/`steny`.
- UI: tlačítko „Rohy listu“, okno výběru rohů, dvě nové volby v bodě 4.
