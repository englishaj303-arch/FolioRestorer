/* Karta „Knihařský zlom“. Samostatný skript: žádné inline styly ani skripty (CSP),
   žádné innerHTML s daty ze serveru. */
(() => {
  "use strict";

  const TOKEN = document.querySelector('meta[name="folio-token"]').content;
  const $ = (sel, kde = document) => kde.querySelector(sel);
  const $$ = (sel, kde = document) => [...kde.querySelectorAll(sel)];

  async function api(cesta, { metoda = "GET", telo = null, hlavicky = {} } = {}) {
    const odpoved = await fetch(cesta, { method: metoda, headers: { "X-Folio-Token": TOKEN, ...hlavicky }, body: telo });
    let data = null;
    try { data = await odpoved.json(); } catch { /* odpověď bez JSON */ }
    if (!odpoved.ok) throw new Error((data && data.chyba) || `Chyba serveru (${odpoved.status})`);
    return data;
  }
  const post = (cesta, obj) => api(cesta, {
    metoda: "POST", telo: JSON.stringify(obj ?? {}), hlavicky: { "Content-Type": "application/json" },
  });

  const FORMATY = ["A4", "A5", "A6", "A7", "A8", "A9", "A3", "A2", "B0", "B1", "B2", "B3", "B4", "B5", "B6",
    "B7", "B8", "B9", "B10", "JIS_B0", "JIS_B1", "JIS_B2", "JIS_B3", "JIS_B4", "JIS_B5", "JIS_B6", "JIS_B7",
    "ARCH_E", "ARCH_C", "ARCH_B", "ARCH_A", "FLSA", "FLSE", "HALFLETTER", "LETTER", "LEGAL", "TABLOID",
    "_11X17", "LEDGER", "ID_1", "ID_2", "ID_3", "CROWN_QUARTO", "LARGE_CROWN_QUARTO", "DEMY_QUARTO",
    "ROYAL_QUARTO", "CROWN_OCTAVO", "LARGE_CROWN_OCTAVO", "DEMY_OCTAVO", "ROYAL_OCTAVO", "SMALL_PAPERBACK",
    "PENGUIN_SMALL_PAPERBACK", "PENGUIN_LARGE_PAPERBACK"];
  const STYLY = [
    ["folio", "Folio – 2 stránky na stranu archu"],
    ["quarto", "Quarto – 4 stránky na stranu archu"],
    ["octavo", "Octavo – 8 stránek na stranu archu"],
    ["sextodecimo", "Sextodecimo – 16 stránek na stranu archu"],
    ["petite16", "Petite – 16 buněk (2 složky po 4 foliích)"],
    ["small18", "Small – 18 buněk (3 složky po 3 foliích)"],
    ["little20", "Little – 20 buněk (složky po 3, 3 a 4 foliích)"],
    ["tiny32", "Tiny – 32 buněk (4 složky po 4 foliích)"],
    ["mini60", "Mini – 60 buněk (složky po 2 a 3 foliích)"],
    ["zine8", "Zine na jeden list – 8 stránek, jednostranně"],
  ];
  const VYCHOZI = {
    zdroj: "export", rozsahStranek: "", rezimVystupu: "both", zdrojOtaceni: "none", papir: "A4", jednotka: "mm",
    vlastniPapir: { sirka: 210, vyska: 297 }, rotaceArchu90: false, typTisku: "duplex", preklopeni: "svisla",
    stylZlomu: "folio", meritkoStranky: "keep_proportional", poziceStranky: "centered",
    okraje: { foreEdge: 0, binding: 0, top: 0, bottom: 0 }, flyleafs: 1, prazdnePozice: "", creepPt: 0,
    slozky: { format: "standard", standardniDelka: 4, vlastniText: "" },
    znacky: {
      foldlines: false, cutlines: false, spineBounds: false, signatureOrder: false,
      sewing: { povoleno: false, okrajPt: 72, pocetBodu: 3, sirkaPaskyPt: 36 },
    },
    nahled: { rezim: "selected", vybraneArchy: "1-2" },
  };
  const kopie = (o) => JSON.parse(JSON.stringify(o));

  let stavZdroje = null;     // odpověď /api/zlom/state
  let infoSeq = 0;
  let infoTimer = null;
  let podpisNahledu = null;  // nastavení, ze kterého vznikl zobrazený náhled
  let pollTimer = null;
  let jobBezi = false;
  let presety = { vestavene: {}, vlastni: {} };
  let nacteno = false;

  // ------------------------------------------------------------ nastavení <-> formulář
  const pole = () => $$("#pohled-zlom [data-k]");
  function cti(o, cesta) { return cesta.split(".").reduce((a, k) => (a == null ? a : a[k]), o); }
  function pis(o, cesta, v) {
    const k = cesta.split(".");
    const posl = k.pop();
    const cil = k.reduce((a, c) => a[c], o);
    cil[posl] = v;
  }
  function nastaveni() {
    const n = kopie(VYCHOZI);
    for (const el of pole()) {
      const k = el.dataset.k;
      if (el.type === "radio") { if (el.checked) pis(n, k, el.value); continue; }
      if (el.type === "checkbox") { pis(n, k, el.checked); continue; }
      if (el.type === "number") {
        const v = parseFloat(el.value);
        pis(n, k, Number.isFinite(v) ? v : cti(VYCHOZI, k));
        continue;
      }
      pis(n, k, el.value);
    }
    return n;
  }
  function zapis(n) {
    for (const el of pole()) {
      const v = cti(n, el.dataset.k);
      if (v === undefined) continue;
      if (el.type === "radio") el.checked = el.value === v;
      else if (el.type === "checkbox") el.checked = !!v;
      else el.value = String(v);
    }
    viditelnost();
  }
  function viditelnost() {
    const n = nastaveni();
    $("#zl-vlastni").hidden = n.zdroj !== "vlastni";
    $("#zl-vlastni-papir").hidden = n.papir !== "CUSTOM";
    $("#zl-sl-std").hidden = n.slozky.format !== "standard";
    $("#zl-sl-vl").hidden = n.slozky.format !== "custom";
    $("#zl-sewing").hidden = !n.znacky.sewing.povoleno;
    $("#zl-vybrane-obal").hidden = n.nahled.rezim !== "selected";
  }

  // ------------------------------------------------------------ dialog (sdílí <dialog id="dlg">)
  function dialog(text, { vstup = false, vychozi = "", jenOk = false } = {}) {
    return new Promise((vyres) => {
      const dlg = $("#dlg");
      const inp = $("#dlg-input");
      const ok = $("#dlg-ok");
      const zrusit = $("#dlg-zrusit");
      $("#dlg-text").textContent = text;
      inp.hidden = !vstup;
      inp.value = vychozi;
      zrusit.hidden = jenOk;
      const hotovo = (v) => { if (dlg.open) dlg.close(v); };
      const naOk = () => hotovo("ok");
      const naZrusit = () => hotovo("zrusit");
      const naEnter = (e) => { if (e.key === "Enter") { e.preventDefault(); naOk(); } };
      ok.addEventListener("click", naOk);
      zrusit.addEventListener("click", naZrusit);
      inp.addEventListener("keydown", naEnter);
      dlg.addEventListener("close", () => {
        ok.removeEventListener("click", naOk);
        zrusit.removeEventListener("click", naZrusit);
        inp.removeEventListener("keydown", naEnter);
        const potvrzeno = dlg.returnValue === "ok";
        vyres(vstup ? (potvrzeno ? inp.value : null) : potvrzeno);
      }, { once: true });
      dlg.returnValue = "";
      dlg.showModal();
      (vstup ? inp : ok).focus();
    });
  }

  function stavText(el, text, druh = "") {
    el.textContent = text;
    el.className = "status" + (druh ? " " + druh : "");
    el.hidden = !text;
  }

  // ------------------------------------------------------------ karty
  function prepniKartu(karta) {
    document.body.dataset.karta = karta;
    $("#pohled-cisteni").hidden = karta !== "cisteni";
    $("#pohled-zlom").hidden = karta !== "zlom";
    for (const t of $$(".karta")) {
      const on = t.dataset.karta === karta;
      t.classList.toggle("on", on);
      t.setAttribute("aria-selected", on ? "true" : "false");
    }
    if (karta === "zlom") {
      if (!nacteno) { nacteno = true; inicializuj(); }
      obnovStavZdroje().then(planujInfo);
    }
  }

  // ------------------------------------------------------------ zdroj
  async function obnovStavZdroje() {
    try {
      stavZdroje = await api("/api/zlom/state");
    } catch (e) {
      stavText($("#zl-stav"), e.message, "chyba");
      return;
    }
    vykresliZdroj();
    const j = stavZdroje.job;
    if (j && j.stav === "bezi") { jobBezi = true; zacniPolling(); }
    vykresliJob(j);
  }
  function vykresliZdroj() {
    const s = stavZdroje;
    if (!s) return;
    const n = nastaveni();
    let text;
    if (n.zdroj === "vlastni") {
      text = s.vlastni ? `Nahráno: ${s.vlastni.nazev} (${s.vlastni.stran} stran).` : "Zatím nebylo nahráno žádné PDF.";
    } else if (s.export.dostupne) {
      text = `Použije se vyčištěné PDF z karty Čištění (${s.export.stran} stran).`;
    } else {
      text = s.nahranychStran
        ? "Vyčištěné PDF zatím neexistuje: exportujte ho na kartě Čištění. Informace níže jsou jen odhad."
        : "Vyčištěné PDF zatím neexistuje. Exportujte ho na kartě Čištění, nebo zvolte vlastní PDF.";
    }
    $("#zl-zdroj-stav").textContent = text;
    $("#zl-smaz-zdroj").hidden = !s.vlastni;
  }
  async function nahrajPdf(soubor) {
    if (!soubor) return;
    stavText($("#zl-stav"), `Nahrávám ${soubor.name}…`);
    try {
      stavZdroje = await api(`/api/zlom/upload?name=${encodeURIComponent(soubor.name)}`, {
        metoda: "POST", telo: soubor, hlavicky: { "Content-Type": "application/pdf" },
      });
      stavText($("#zl-stav"), "");
      vykresliZdroj();
      zneplatniNahled();
      planujInfo();
    } catch (e) {
      stavText($("#zl-stav"), e.message, "chyba");
    }
  }

  // ------------------------------------------------------------ informace o zlomu
  function planujInfo() {
    clearTimeout(infoTimer);
    infoTimer = setTimeout(nactiInfo, 250);
  }
  function radek(rodic, text) {
    const li = document.createElement("li");
    li.textContent = text;
    rodic.append(li);
  }
  function naplnSeznam(el, polozky) {
    el.replaceChildren();
    for (const p of polozky) radek(el, p);
    el.hidden = !polozky.length;
  }
  async function nactiInfo() {
    const seq = ++infoSeq;
    let info;
    try {
      info = await post("/api/zlom/info", nastaveni());
    } catch (e) {
      if (seq !== infoSeq) return;
      $("#zl-info").textContent = "";
      $("#zl-rozmery").textContent = "";
      naplnSeznam($("#zl-navod"), []);
      naplnSeznam($("#zl-poznamky"), []);
      naplnSeznam($("#zl-varovani"), [e.message]);
      return;
    }
    if (seq !== infoSeq) return;
    const si = info.signatureInfo;
    const prvky = [
      ["Celkem stran", si.total_pages],
      ["Zpracováno ze zdroje", si.processed_pdf_pages],
      ["Stran předsádek", si.flyleaf_pages],
      ["Archů", si.total_sheets],
      ["Složek", si.number_of_signatures],
      ["Uspořádání", `${si.signature_arrangement.join(" + ") || "–"} ${si.arrangement_unit}`],
    ];
    const lista = $("#zl-info");
    lista.replaceChildren();
    for (const [k, v] of prvky) {
      const b = document.createElement("span");
      b.className = "zl-bunka";
      const jm = document.createElement("small");
      jm.textContent = k;
      const hod = document.createElement("strong");
      hod.textContent = String(v);
      b.append(jm, hod);
      lista.append(b);
    }
    const r = info.rozmery;
    const casti = [`Mřížka: ${r.mrizka}`, `arch ${r.archW} × ${r.archH} pt`, `buňka ${r.bunkaW} × ${r.bunkaH} pt`];
    if (r.zdroj) {
      casti.push(`zdrojová stránka ${r.zdroj[0]} × ${r.zdroj[1]} pt`);
      casti.push(`na stránce ${r.naStrance[0]} × ${r.naStrance[1]} pt`);
      casti.push(`měřítko ${r.meritko[0]} × ${r.meritko[1]}`);
      const o = r.odsazeni;
      casti.push(`odsazení od hřbetu ${o.odHrbetu}, shora ${o.shora}, od přední hrany ${o.odPredniHrany}, zdola ${o.zdola} pt`);
    }
    if (r.otoceno) casti.push("stránky jsou na archu otočeny o 90°");
    $("#zl-rozmery").textContent = casti.join(" · ");
    naplnSeznam($("#zl-navod"), info.navod || []);
    naplnSeznam($("#zl-poznamky"), info.poznamky || []);
    naplnSeznam($("#zl-varovani"), info.varovani || []);
    zkontrolujZastarani();
  }

  // ------------------------------------------------------------ náhled
  const podpis = () => JSON.stringify(nastaveni());
  function zneplatniNahled() { zkontrolujZastarani(); }
  function zkontrolujZastarani() {
    $("#zl-zastarale").hidden = podpisNahledu === null || podpisNahledu === podpis();
  }
  async function ukazNahled() {
    const tl = $("#zl-btn-nahled");
    const kontejner = $("#zl-nahled");
    tl.disabled = true;
    const snimek = podpis();
    stavText($("#zl-stav"), "Počítám náhled…");
    try {
      const odp = await post("/api/zlom/preview", JSON.parse(snimek));
      kontejner.replaceChildren();
      for (const o of odp.obrazky) {
        const fig = document.createElement("figure");
        fig.className = "zl-arch";
        const img = document.createElement("img");
        img.src = o.dataUrl;
        img.width = o.sirka;
        img.height = o.vyska;
        img.alt = `Arch ${o.arch}, ${o.strana}`;
        const cap = document.createElement("figcaption");
        cap.textContent = `Arch ${o.arch} – ${o.strana}`;
        fig.append(img, cap);
        kontejner.append(fig);
      }
      if (!odp.obrazky.length) {
        const p = document.createElement("p");
        p.className = "empty";
        p.textContent = "Není co zobrazit.";
        kontejner.append(p);
      }
      podpisNahledu = snimek;
      naplnSeznam($("#zl-varovani"), odp.varovani || []);
      stavText($("#zl-stav"), "");
    } catch (e) {
      stavText($("#zl-stav"), e.message, "chyba");
    } finally {
      tl.disabled = false;
      zkontrolujZastarani();
    }
  }

  // ------------------------------------------------------------ generování
  async function spust(zkusebni) {
    stavText($("#zl-stav"), "");
    try {
      await post(zkusebni ? "/api/zlom/test" : "/api/zlom/generate", nastaveni());
    } catch (e) {
      stavText($("#zl-stav"), e.message, "chyba");
      return;
    }
    jobBezi = true;
    $("#zl-btn-stahnout").hidden = true;
    zacniPolling();
    vykresliJob({ stav: "bezi", aktualni: 0, celkem: 0, zprava: "Spouštím…", varovani: [] });
  }
  function zacniPolling() {
    clearTimeout(pollTimer);
    const kolo = async () => {
      let j = null;
      try { j = await api("/api/zlom/status"); } catch { /* server chvíli neodpovídá */ }
      if (j) vykresliJob(j);
      if (!j || j.stav === "bezi") pollTimer = setTimeout(kolo, 700);
      else jobBezi = false;
    };
    pollTimer = setTimeout(kolo, 300);
  }
  function vykresliJob(j) {
    const bezi = !!j && j.stav === "bezi";
    const pg = $("#zl-pg");
    pg.hidden = !bezi;
    if (bezi) {
      pg.max = j.celkem || 100;
      pg.value = j.aktualni || 0;
    }
    $("#zl-btn-gen").disabled = bezi;
    $("#zl-btn-test").disabled = bezi;
    $("#zl-btn-zrusit").hidden = !bezi;
    $("#zl-btn-stahnout").hidden = !(j && j.stav === "hotovo");
    const det = $("#zl-job-varovani");
    const vaz = (j && j.varovani) || [];
    det.hidden = !vaz.length;
    if (vaz.length) {
      $("summary", det).textContent = `Upozornění (${vaz.length})`;
      const ul = $("ul", det);
      ul.replaceChildren();
      for (const v of vaz) radek(ul, v);
    }
    if (!j) { stavText($("#zl-stav"), ""); return; }
    if (j.stav === "chyba") stavText($("#zl-stav"), j.chyba || "Generování selhalo.", "chyba");
    else if (j.stav === "hotovo") stavText($("#zl-stav"), `Hotovo (${j.pocet_stran} stran).`, "ok");
    else if (j.stav === "zruseno") stavText($("#zl-stav"), j.zprava || "Zrušeno.");
    else if (bezi) {
      const dil = j.celkem ? ` (${j.aktualni}/${j.celkem})` : "";
      stavText($("#zl-stav"), (j.zprava || "Pracuji…") + dil);
    }
  }
  async function stahni() {
    try {
      const { listek } = await post("/api/zlom/listek");
      const a = document.createElement("a");
      a.href = `/api/export/download?listek=${encodeURIComponent(listek)}`;
      a.download = "";
      document.body.append(a);
      a.click();
      a.remove();
    } catch (e) {
      stavText($("#zl-stav"), e.message, "chyba");
    }
  }

  // ------------------------------------------------------------ předvolby
  async function nactiPresety() {
    try { presety = await api("/api/zlom/presety"); } catch { return; }
    const sel = $("#zl-sel-preset");
    sel.replaceChildren();
    const nic = document.createElement("option");
    nic.value = "";
    nic.textContent = "(vlastní nastavení)";
    sel.append(nic);
    for (const [skup, popis] of [["vestavene", "Vestavěné"], ["vlastni", "Moje"]]) {
      const jmena = Object.keys(presety[skup] || {});
      if (!jmena.length) continue;
      const og = document.createElement("optgroup");
      og.label = popis;
      for (const j of jmena) {
        const o = document.createElement("option");
        o.value = `${skup}:${j}`;
        o.textContent = j;
        og.append(o);
      }
      sel.append(og);
    }
    $("#zl-preset-smaz").disabled = true;
  }
  function pouzijPreset() {
    const v = $("#zl-sel-preset").value;
    $("#zl-preset-smaz").disabled = !v.startsWith("vlastni:");
    if (!v) return;
    const [skup, ...zbytek] = v.split(":");
    const hodnoty = (presety[skup] || {})[zbytek.join(":")];
    if (!hodnoty) return;
    const stavajici = nastaveni();
    const novy = kopie(VYCHOZI);
    // zdroj, rozsah, prázdné pozice a náhled patří ke konkrétní knize, předvolba je nemění
    for (const k of ["zdroj", "rozsahStranek", "prazdnePozice", "nahled"]) novy[k] = stavajici[k];
    const slij = (cil, zdroj) => {
      for (const [k, h] of Object.entries(zdroj)) {
        if (h && typeof h === "object" && !Array.isArray(h) && cil[k] && typeof cil[k] === "object") slij(cil[k], h);
        else if (k in cil) cil[k] = h;
      }
    };
    slij(novy, hodnoty);
    zapis(novy);
    zmena();
  }
  async function ulozPreset() {
    const nazev = await dialog("Název předvolby zlomu:", { vstup: true, vychozi: "" });
    if (!nazev || !nazev.trim()) return;
    try {
      presety = await post("/api/zlom/presety/uloz", { nazev: nazev.trim(), hodnoty: nastaveni() });
      await nactiPresety();
      $("#zl-sel-preset").value = `vlastni:${nazev.trim().slice(0, 60)}`;
      $("#zl-preset-smaz").disabled = !$("#zl-sel-preset").value.startsWith("vlastni:");
    } catch (e) {
      await dialog(e.message, { jenOk: true });
    }
  }
  async function smazPreset() {
    const v = $("#zl-sel-preset").value;
    if (!v.startsWith("vlastni:")) return;
    const jm = v.slice("vlastni:".length);
    if (!(await dialog(`Smazat předvolbu „${jm}“?`))) return;
    try {
      await post("/api/zlom/presety/smazat", { nazev: jm });
      await nactiPresety();
    } catch (e) {
      await dialog(e.message, { jenOk: true });
    }
  }

  // ------------------------------------------------------------ události
  function zmena() {
    if (!jobBezi) {  // změněné nastavení: starý výsledek už mu neodpovídá
      $("#zl-btn-stahnout").hidden = true;
      if ($("#zl-stav").classList.contains("ok")) stavText($("#zl-stav"), "");
    }
    viditelnost();
    vykresliZdroj();
    zkontrolujZastarani();
    planujInfo();
  }
  function inicializuj() {
    const papir = $("#zl-papir");
    for (const f of FORMATY) {
      const o = document.createElement("option");
      o.value = f;
      o.textContent = f.replace(/^_/, "").replaceAll("_", " ");
      papir.append(o);
    }
    const vl = document.createElement("option");
    vl.value = "CUSTOM";
    vl.textContent = "Vlastní rozměr…";
    papir.append(vl);
    const styl = $("#zl-styl");
    for (const [k, t] of STYLY) {
      const o = document.createElement("option");
      o.value = k;
      o.textContent = t;
      styl.append(o);
    }
    zapis(VYCHOZI);

    const panel = $("#pohled-zlom");
    panel.addEventListener("input", (e) => { if (e.target.closest("[data-k]")) zmena(); });
    panel.addEventListener("change", (e) => { if (e.target.closest("[data-k]")) zmena(); });
    $("#zl-sel-preset").addEventListener("change", pouzijPreset);
    $("#zl-preset-uloz").addEventListener("click", ulozPreset);
    $("#zl-preset-smaz").addEventListener("click", smazPreset);
    $("#zl-vychozi").addEventListener("click", () => {
      const s = nastaveni();
      const v = kopie(VYCHOZI);
      v.zdroj = s.zdroj;
      zapis(v);
      $("#zl-sel-preset").value = "";
      zmena();
    });

    const drop = $("#zl-drop");
    const vyber = $("#zl-in-soubor");
    drop.addEventListener("click", () => vyber.click());
    drop.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); vyber.click(); }
    });
    vyber.addEventListener("change", () => { const f = vyber.files[0]; vyber.value = ""; nahrajPdf(f); });
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("nad"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("nad"));
    drop.addEventListener("drop", (e) => {
      e.preventDefault();
      drop.classList.remove("nad");
      nahrajPdf(e.dataTransfer?.files?.[0]);
    });
    $("#zl-smaz-zdroj").addEventListener("click", async () => {
      try {
        stavZdroje = await post("/api/zlom/zdroj/smazat");
        vykresliZdroj();
        planujInfo();
      } catch (e) {
        stavText($("#zl-stav"), e.message, "chyba");
      }
    });

    $("#zl-btn-nahled").addEventListener("click", ukazNahled);
    $("#zl-btn-test").addEventListener("click", () => spust(true));
    $("#zl-btn-gen").addEventListener("click", () => spust(false));
    $("#zl-btn-stahnout").addEventListener("click", stahni);
    $("#zl-btn-zrusit").addEventListener("click", async () => {
      try { await post("/api/zlom/cancel"); } catch { /* už skončilo */ }
    });
    nactiPresety();
  }

  for (const t of $$(".karta")) t.addEventListener("click", () => prepniKartu(t.dataset.karta));
  document.body.dataset.karta = "cisteni";
})();
