(() => {
  "use strict";

  const TOKEN = document.querySelector('meta[name="folio-token"]').content;
  const $ = (sel) => document.querySelector(sel);

  // ---------------------------------------------------------------- API
  async function api(cesta, { metoda = "GET", telo = null, hlavicky = {}, signal = null } = {}) {
    const odpoved = await fetch(cesta, {
      method: metoda,
      headers: { "X-Folio-Token": TOKEN, ...hlavicky },
      body: telo,
      signal,
    });
    let data = null;
    try { data = await odpoved.json(); } catch { /* odpověď bez JSON */ }
    if (!odpoved.ok) {
      throw new Error((data && data.chyba) || `Chyba serveru (${odpoved.status})`);
    }
    return data;
  }
  const post = (cesta, obj, signal) =>
    api(cesta, {
      metoda: "POST",
      telo: JSON.stringify(obj ?? {}),
      hlavicky: { "Content-Type": "application/json" },
      signal,
    });

  // ---------------------------------------------------------------- stav
  let stav = { strany: [], celkem: 0, export: null, ocr: { dostupne: false, jazyky: [] }, misto: { volne: 0, zbyva_limit: 0 } };
  let aktualniId = null;      // právě zobrazená stránka
  let kotvaId = null;         // kotva výběru rozsahem (Shift + klik)
  let vybrane = new Set();    // vybrané stránky (pro hromadné akce)
  let aktList = 0;            // 0 = levý, 1 = pravý list dvoustrany
  let retusAktivni = false;
  let rohyOtevreno = false;
  let retusPocet = 0;         // počet tahů retuše na zobrazeném listu
  let nahledSeq = 0;
  let nahledAbort = null;
  let nahledTimer = null;
  let pollTimer = null;
  let videlBezi = false;      // export běžel během této návštěvy stránky
  let tazene = [];            // ID stránek přetahovaných myší
  let presety = { vestavene: {}, vlastni: {} };

  // ---------------------------------------------------------------- pomocné
  const PRIPONY = new Set([".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"]);
  const pripona = (n) => { const i = n.lastIndexOf("."); return i < 0 ? "" : n.slice(i).toLowerCase(); };
  const razeni = new Intl.Collator("cs", { numeric: true, sensitivity: "base" });
  const omez = (v, min, max) => Math.max(min, Math.min(max, v));
  const gb = (b) => (b / 1024 ** 3).toFixed(1) + " GB";

  function nastavStatus(el, text, druh = "") {
    el.textContent = text;
    el.className = "status" + (druh ? " " + druh : "") + (el.id === "nahravani" ? " multiline" : "");
    el.hidden = !text;
  }

  function formatCas(s) {
    if (s < 60) return `${s} s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m} min ${s % 60} s`;
    return `${Math.floor(m / 60)} h ${m % 60} min`;
  }

  function nastaveni() {
    return {
      odzlouteni: +$("#sl-odzlouteni").value,
      jas: +$("#sl-jas").value,
      jadro: +$("#sl-jadro").value,
      bleed: +$("#sl-bleed").value,
      prah: +$("#sl-prah").value,
      ilustrace: +$("#sl-ilustrace").value,
      dvoustrany: $("#chk-dvoustrany").checked,
      orez: $("#chk-orez").checked,
      narovnat: $("#chk-narovnat").checked,
      deskew: $("#chk-deskew").checked,
      desky: $("#chk-desky").checked,
      steny: $("#chk-steny").checked,
      cernobile: $("#chk-cernobile").checked,
      dpi: omez(parseInt($("#in-dpi").value, 10) || 250, 72, 600),
      kvalita: omez(parseInt($("#in-kvalita").value, 10) || 88, 50, 98),
    };
  }

  const indexAktualni = () => stav.strany.findIndex((s) => s.id === aktualniId);
  const aktualniStrana = () => stav.strany.find((s) => s.id === aktualniId) || null;
  let podpisVysledku = null; // stav stránek a nastavení, ze kterého vzniklo stahované PDF
  const podpisStavu = () => JSON.stringify([
    stav.strany, nastaveni(), $("#chk-sjednotit").checked, $("#chk-ocr").checked, vybraneJazykyOcr(),
  ]);
  function zneplatniVysledek() {
    if (podpisVysledku === null || exportBezi()) return;
    if (podpisStavu() !== podpisVysledku) {
      podpisVysledku = null;
      $("#btn-stahnout").hidden = true;
      nastavStatus($("#export-stav"), "Stránky nebo nastavení se změnily – exportujte znovu.");
    }
  }
  // Vlastní dialog místo window.confirm / prompt / alert (prohlížeč je může potlačit).
  function zobrazDialog(text, { vstup = false, vychozi = "", jenOk = false } = {}) {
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
  const potvrd = (text) => zobrazDialog(text);
  const upozorni = (text) => zobrazDialog(text, { jenOk: true });

  const exportBezi = () => !!(stav.export && stav.export.stav === "bezi");
  const cile = () => (vybrane.size ? [...vybrane] : aktualniId != null ? [aktualniId] : []);

  // ---------------------------------------------------------------- miniatury (načítané líně)
  const miniCache = new Map(); // "id:otočení" -> objectURL
  const miniFronta = [];
  let miniBezi = 0;
  const miniKlic = (img) => `${img.dataset.id}:${img.dataset.otoceni}`;

  async function nactiMiniaturu(img) {
    if (!img.isConnected || !stav.strany.some((s) => s.id === +img.dataset.id)) return;
    const klic = miniKlic(img);
    try {
      const r = await fetch(`/api/thumb?id=${encodeURIComponent(img.dataset.id)}&r=${encodeURIComponent(img.dataset.otoceni)}`, {
        headers: { "X-Folio-Token": TOKEN },
      });
      if (!r.ok) throw new Error("miniatura");
      const url = URL.createObjectURL(await r.blob());
      miniCache.set(klic, url);
      if (img.isConnected) img.src = url;
    } catch {
      img.classList.add("chyba");
    }
  }
  function miniDalsi() {
    while (miniBezi < 3 && miniFronta.length) {
      const img = miniFronta.shift();
      miniBezi++;
      nactiMiniaturu(img).finally(() => { miniBezi--; miniDalsi(); });
    }
  }
  const miniObserver = new IntersectionObserver((zaznamy) => {
    for (const z of zaznamy) {
      if (!z.isIntersecting) continue;
      miniObserver.unobserve(z.target);
      miniFronta.push(z.target);
    }
    miniDalsi();
  }, { root: $("#seznam-stran"), rootMargin: "300px" });

  function uvolniMiniatury() {
    const zive = new Set(stav.strany.map((s) => `${s.id}:${s.otocit}`));
    for (const [klic, url] of miniCache) {
      if (!zive.has(klic)) { URL.revokeObjectURL(url); miniCache.delete(klic); }
    }
  }

  // ---------------------------------------------------------------- seznam stránek
  const MINI_SIRKY = [80, 110, 150, 190, 240];
  let miniStupen = 2;
  function nastavMiniVelikost(stupen) {
    miniStupen = Math.max(0, Math.min(MINI_SIRKY.length - 1, stupen));
    $("#seznam-stran").style.setProperty("--mini-w", `${MINI_SIRKY[miniStupen]}px`);
    $("#btn-mini-mensi").disabled = miniStupen === 0;
    $("#btn-mini-vetsi").disabled = miniStupen === MINI_SIRKY.length - 1;
  }

  function radek(s, poradi, pocetVSouboru) {
    const li = document.createElement("li");
    li.dataset.id = s.id;
    li.draggable = true;
    li.setAttribute("role", "option");
    const nazev = `${poradi + 1}. ${s.soubor}` + (pocetVSouboru > 1 ? ` – str. ${s.cislo}` : "");
    li.title = nazev;

    const okno = document.createElement("div");
    okno.className = "okno";

    const img = document.createElement("img");
    img.className = "mini";
    img.alt = `Stránka ${poradi + 1}`;
    img.draggable = false;
    img.dataset.id = s.id;
    img.dataset.otoceni = s.otocit;
    const klic = miniKlic(img);
    if (miniCache.has(klic)) img.src = miniCache.get(klic);
    else miniObserver.observe(img);

    const znacky = document.createElement("span");
    znacky.className = "znacky";
    const pridejZnacku = (text, titulek) => {
      const z = document.createElement("span");
      z.className = "znacka";
      z.textContent = text;
      z.title = titulek;
      znacky.append(z);
    };
    if (s.original) pridejZnacku("orig.", "Bez čištění");
    if (s.puvodni_ilustrace) pridejZnacku("ilustr.", "Původní ilustrace (obrázky se nečistí)");
    if (s.nedelit) pridejZnacku("⇔", "Dvoustrana se nedělí");
    if (s.otocit) pridejZnacku(`↻${s.otocit}`, `Otočeno o ${s.otocit}°`);
    if (s.retus) pridejZnacku("✎", "Retušováno");
    if (s.rohy) pridejZnacku("⛶", "Rohy listu zadány ručně");

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "odeber";
    btn.textContent = "✕";
    btn.title = "Odebrat stránku";
    btn.setAttribute("aria-label", `Odebrat stránku ${poradi + 1}`);
    btn.disabled = exportBezi();
    btn.tabIndex = -1; // odebrání jde i klávesou Delete nebo tlačítkem v liště (žádný zbytečný tabulátor)
    btn.addEventListener("click", (e) => { e.stopPropagation(); smazStrany([s.id]); });

    okno.append(img, znacky, btn);
    const cislo = document.createElement("span");
    cislo.className = "cislo";
    cislo.textContent = String(poradi + 1);

    li.append(okno, cislo);
    return li;
  }

  function vykresliSeznam() {
    const ul = $("#seznam-stran");
    const pocty = new Map();
    for (const s of stav.strany) pocty.set(s.soubor, (pocty.get(s.soubor) || 0) + 1);
    const frag = document.createDocumentFragment();
    stav.strany.forEach((s, i) => frag.append(radek(s, i, pocty.get(s.soubor))));
    ul.replaceChildren(frag);
    oznacRadky();

    const bezi = exportBezi();
    $("#pocet-stran").textContent = stav.celkem ? `${stav.celkem} stran` : "Žádné stránky";
    $("#btn-vymazat").disabled = !stav.celkem || bezi;
    $("#btn-smazat-vybrane").disabled = !stav.celkem || bezi;
    $("#btn-seznam-otocit-l").disabled = !stav.celkem || bezi;
    $("#btn-seznam-otocit-p").disabled = !stav.celkem || bezi;
    $("#napoveda-seznam").hidden = !stav.celkem;
    $("#btn-soubory").disabled = bezi;
    $("#btn-slozka").disabled = bezi;
    $("#btn-export").disabled = !stav.celkem || bezi;
  }

  function oznacRadky() {
    for (const li of $("#seznam-stran").children) {
      const id = +li.dataset.id;
      li.classList.toggle("vybrana", vybrane.has(id));
      li.classList.toggle("aktualni", id === aktualniId);
      li.setAttribute("aria-selected", String(vybrane.has(id)));
      if (id === aktualniId) li.setAttribute("aria-current", "true");
      else li.removeAttribute("aria-current");
    }
    const n = vybrane.size;
    $("#btn-smazat-vybrane").title = n > 1 ? `Odebrat vybrané stránky (${n}) – Delete` : "Odebrat vybranou stránku (Delete)";
    const akt = $("#seznam-stran").querySelector("li.aktualni");
    if (akt) akt.scrollIntoView({ block: "nearest" });
  }

  function vykresliNavigator() {
    const slider = $("#sl-strana");
    const i = indexAktualni();
    slider.max = Math.max(1, stav.celkem);
    slider.value = i + 1;
    slider.disabled = stav.celkem < 2;
    $("#btn-prev").disabled = i <= 0;
    $("#btn-next").disabled = i < 0 || i >= stav.celkem - 1;
    const s = aktualniStrana();
    $("#lbl-strana").textContent = s ? `${i + 1} / ${stav.celkem} – ${s.soubor}, str. ${s.cislo}` : "–";
  }

  function vykresliNastroje() {
    const s = aktualniStrana();
    const bezi = exportBezi();
    const aktivni = !!s && !bezi;
    for (const id of ["#btn-nedelit", "#btn-original", "#btn-puvodni-ilustrace", "#btn-otocit-l", "#btn-otocit-p", "#btn-retus", "#btn-rohy"]) {
      $(id).disabled = !aktivni;
    }
    const vybraneStrany = stav.strany.filter((p) => cile().includes(p.id));
    const vsechny = (klic) => vybraneStrany.length > 0 && vybraneStrany.every((p) => p[klic]);
    $("#btn-nedelit").classList.toggle("on", vsechny("nedelit"));
    $("#btn-original").classList.toggle("on", vsechny("original"));
    $("#btn-puvodni-ilustrace").classList.toggle("on", vsechny("puvodni_ilustrace"));
    $("#btn-puvodni-ilustrace").setAttribute("aria-pressed", String(vsechny("puvodni_ilustrace")));
    $("#btn-nedelit").setAttribute("aria-pressed", String(vsechny("nedelit")));
    $("#btn-original").setAttribute("aria-pressed", String(vsechny("original")));
    $("#btn-retus").setAttribute("aria-pressed", String(retusAktivni));
    const viceVybranych = vybraneStrany.length > 1;
    $("#btn-retus").disabled = !aktivni || viceVybranych;
    $("#btn-retus").title = viceVybranych
      ? "Retuš lze používat jen při výběru jedné stránky"
      : "Retušovací štětec: přetáhněte myší přes skvrnu nebo razítko";
    $("#nastroje-strany > span.muted").textContent =
      vybraneStrany.length > 1 ? `Vybrané stránky (${vybraneStrany.length}):` : "Tato stránka:";
    $("#lbl-otoceni").textContent = s && s.otocit ? `otočeno o ${s.otocit}°` : "";
    const zobrazRetus = retusAktivni && !!s;
    $("#btn-retus").classList.toggle("on", retusAktivni);
    $("#btn-rohy").classList.toggle("on", !!(s && s.rohy));
    $("#btn-rohy").disabled = !aktivni || vybraneStrany.length > 1;
    $("#retus-ovl").hidden = !zobrazRetus;
    $("#btn-retus-zpet").hidden = !zobrazRetus;
    $("#btn-retus-smazat").hidden = !zobrazRetus;
    $("#btn-retus-hotovo").hidden = !zobrazRetus;
    $("#btn-retus-zpet").disabled = retusPocet === 0;
    $("#btn-retus-smazat").disabled = retusPocet === 0;
  }

  async function nactiStav({ nahled = false } = {}) {
    const puvodniIndex = indexAktualni();
    stav = await api("/api/state");
    $("#verze").textContent = stav.verze ? `v${stav.verze}` : "";
    const existuje = new Set(stav.strany.map((s) => s.id));
    vybrane = new Set([...vybrane].filter((id) => existuje.has(id)));
    if (!existuje.has(aktualniId)) {
      const novy = stav.strany[omez(puvodniIndex, 0, stav.strany.length - 1)];
      aktualniId = novy ? novy.id : null;
      aktList = 0;
      retusPocet = 0;
      if (retusAktivni) nastavRetus(false); // retuš patřila smazané stránce
      nahled = true;
    }
    if (!existuje.has(kotvaId)) kotvaId = aktualniId;
    if (aktualniId != null && vybrane.size === 0) vybrane.add(aktualniId);
    uvolniMiniatury();
    vykresliSeznam();
    vykresliNavigator();
    vykresliNastroje();
    vykresliOcr();
    zneplatniVysledek();
    if (stav.celkem === 0) zobrazPrazdny();
    else if (nahled) naplanujNahled(60);
    if (exportBezi()) zacniPolling();
  }

  function vyberStranu(id, { ctrl = false, shift = false } = {}) {
    const kotva = kotvaId ?? aktualniId;
    if (shift && kotva != null) {
      const ids = stav.strany.map((s) => s.id);
      const a = ids.indexOf(kotva);
      const b = ids.indexOf(id);
      if (a !== -1 && b !== -1) {
        vybrane = new Set(ids.slice(Math.min(a, b), Math.max(a, b) + 1));
        kotvaId = kotva;
      } else {
        vybrane = new Set([id]);
        kotvaId = id;
      }
    } else if (ctrl) {
      if (vybrane.has(id) && vybrane.size > 1) vybrane.delete(id);
      else vybrane.add(id);
      kotvaId = id;
    } else {
      vybrane = new Set([id]);
      kotvaId = id;
    }
    aktualniId = id;
    aktList = 0;
    retusPocet = 0;
    if (retusAktivni) nastavRetus(false);
    vykresliNavigator();
    vykresliNastroje();
    oznacRadky();
    naplanujNahled(120);
  }

  async function smazStrany(ids) {
    if (!ids.length || exportBezi()) return;
    zrusNahled();
    const tl = $("#btn-smazat-vybrane");
    tl.disabled = true;
    try {
      await post("/api/pages/delete", { ids });
      await nactiStav();
    } catch (e) { nastavStatus($("#nahravani"), e.message, "chyba"); }
    finally { tl.disabled = exportBezi(); }
  }

  async function vymazVse() {
    if (stav.celkem > 0 && !(await potvrd("Opravdu odebrat všechny stránky a zahodit provedené úpravy?"))) return;
    zrusNahled();
    const tl = $("#btn-vymazat");
    tl.disabled = true;
    try {
      await post("/api/clear");
      vybrane.clear();
      aktualniId = null;
      await nactiStav();
      nastavStatus($("#nahravani"), "");
    } catch (e) { nastavStatus($("#nahravani"), e.message, "chyba"); }
    finally { tl.disabled = exportBezi(); }
  }

  // ---------------------------------------------------------------- řazení stránek přetahováním
  function zrusZnackyPretahovani() {
    for (const li of $("#seznam-stran").children) li.classList.remove("cil-pred", "cil-po", "tazeno");
  }

  function propojPretahovani() {
    const ul = $("#seznam-stran");
    ul.addEventListener("click", (e) => {
      const li = e.target.closest("li");
      if (li) vyberStranu(+li.dataset.id, { ctrl: e.ctrlKey || e.metaKey, shift: e.shiftKey });
    });
    ul.addEventListener("dragstart", (e) => {
      const li = e.target.closest("li");
      if (!li || exportBezi()) { e.preventDefault(); return; }
      const id = +li.dataset.id;
      if (!vybrane.has(id)) { vybrane = new Set([id]); oznacRadky(); }
      tazene = stav.strany.map((s) => s.id).filter((i) => vybrane.has(i));
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", "folio-stranky");
      for (const l of ul.children) if (vybrane.has(+l.dataset.id)) l.classList.add("tazeno");
    });
    ul.addEventListener("dragover", (e) => {
      if (!tazene.length) return;
      e.preventDefault();
      for (const l of ul.children) l.classList.remove("cil-pred", "cil-po");
      const li = e.target.closest("li");
      if (!li) return;
      const r = li.getBoundingClientRect();
      li.classList.add(e.clientY < r.top + r.height / 2 ? "cil-pred" : "cil-po");
    });
    ul.addEventListener("drop", async (e) => {
      if (!tazene.length) return;
      e.preventDefault();
      const li = e.target.closest("li");
      const presouvane = tazene;
      tazene = [];
      zrusZnackyPretahovani();
      if (!li) return;
      const cilId = +li.dataset.id;
      if (presouvane.includes(cilId)) return;
      const r = li.getBoundingClientRect();
      const pred = e.clientY < r.top + r.height / 2;
      const zbytek = stav.strany.map((s) => s.id).filter((i) => !presouvane.includes(i));
      let pozice = zbytek.indexOf(cilId);
      if (!pred) pozice++;
      const nove = [...zbytek.slice(0, pozice), ...presouvane, ...zbytek.slice(pozice)];
      try {
        await post("/api/pages/reorder", { poradi: nove });
        await nactiStav();
      } catch (err) { nastavStatus($("#nahravani"), err.message, "chyba"); }
    });
    ul.addEventListener("dragend", () => { tazene = []; zrusZnackyPretahovani(); });
  }

  // ---------------------------------------------------------------- nahrávání
  async function nahrajSoubory(seznam) {
    const platne = seznam.filter((x) => PRIPONY.has(pripona(x.file.name)));
    const preskoceno = seznam.length - platne.length;
    if (!platne.length) {
      nastavStatus($("#nahravani"), "Nebyly nalezeny žádné podporované soubory.", "chyba");
      return;
    }
    // předběžná kontrola místa (server ji ověřuje také)
    await nactiStav();
    const soucet = platne.reduce((s, x) => s + x.file.size, 0);
    if (soucet > stav.misto.zbyva_limit) {
      nastavStatus($("#nahravani"), `Soubory (${gb(soucet)}) překračují celkový limit nahraných dat (zbývá ${gb(stav.misto.zbyva_limit)}).`, "chyba");
      return;
    }
    if (soucet > stav.misto.volne) {
      nastavStatus($("#nahravani"), `Na disku není dost místa: soubory mají ${gb(soucet)}, k dispozici je ${gb(stav.misto.volne)}.`, "chyba");
      return;
    }
    platne.sort((a, b) => razeni.compare(a.cesta, b.cesta));

    const chyby = [];
    for (let i = 0; i < platne.length; i++) {
      const { file } = platne[i];
      nastavStatus($("#nahravani"), `Nahrávám ${i + 1} / ${platne.length}: ${file.name}`);
      try {
        await api(`/api/upload?name=${encodeURIComponent(file.name)}`, {
          metoda: "POST",
          telo: file,
          hlavicky: { "Content-Type": "application/octet-stream" },
        });
      } catch (e) {
        chyby.push(e.message);
        if (/export|místa|limit/i.test(e.message)) break;
      }
    }
    const ok = platne.length - chyby.length;
    const melStranky = stav.celkem > 0;
    // náhled se přepočítá jen tehdy, když nějaký soubor přibyl
    await nactiStav({ nahled: ok > 0 && (!melStranky || aktualniId == null) });

    let text = `Přidáno souborů: ${ok}.`;
    if (preskoceno) text += ` Přeskočeno nepodporovaných: ${preskoceno}.`;
    if (chyby.length) text += `\nProblémy (${chyby.length}):\n` + chyby.slice(0, 5).join("\n")
      + (chyby.length > 5 ? `\n… a dalších ${chyby.length - 5}` : "");
    nastavStatus($("#nahravani"), text, chyby.length ? "chyba" : "ok");
  }

  const zVstupu = (input) =>
    [...input.files].map((file) => ({ file, cesta: file.webkitRelativePath || file.name }));

  // Rekurzivní čtení přetažených složek. Položky je nutné vyzvednout synchronně
  // a readEntries() vrací dávky (Chromium max. 100 položek), proto se nejdřív
  // načtou všechny dávky jedné složky a teprve potom se prochází rekurzivně.
  async function souboryZDrop(ev) {
    const polozky = [...ev.dataTransfer.items]
      .filter((i) => i.kind === "file")
      .map((i) => (i.webkitGetAsEntry ? i.webkitGetAsEntry() : null))
      .filter(Boolean);
    const vysledek = [];
    const MAX_SOUBORU = 5000;
    const cteniDavek = (reader) => new Promise((ok, ko) => reader.readEntries(ok, ko));

    async function projdi(entry, predpona) {
      if (vysledek.length >= MAX_SOUBORU) return;
      if (entry.isFile) {
        const file = await new Promise((ok, ko) => entry.file(ok, ko));
        vysledek.push({ file, cesta: predpona + file.name });
      } else if (entry.isDirectory) {
        const reader = entry.createReader();
        const vsechny = [];
        for (;;) {
          const davka = await cteniDavek(reader);
          if (!davka.length) break;
          vsechny.push(...davka);
        }
        for (const e of vsechny) {
          if (vysledek.length >= MAX_SOUBORU) break;
          await projdi(e, predpona + entry.name + "/");
        }
      }
    }
    for (const e of polozky) await projdi(e, "");
    return vysledek;
  }

  // ---------------------------------------------------------------- náhled
  function zobrazPrazdny() {
    nahledAbort?.abort();
    nahledSeq++;
    $("#cmp").hidden = true;
    nastavBusy(false);
    $("#nahled-prazdny").hidden = false;
    $("#seg-list").hidden = true;
    $("#stat").textContent = "Tip: táhněte myší po náhledu pro posun dělicí čáry PŘED / PO.";
  }

  // Zruší naplánovaný i rozpracovaný náhled (např. před smazáním stránky, aby se
  // nepožadoval náhled stránky, která už neexistuje).
  function zrusNahled() {
    clearTimeout(nahledTimer);
    nahledAbort?.abort();
    nahledSeq++;
    nastavBusy(false);
  }

  function naplanujNahled(zpozdeni = 300) {
    clearTimeout(nahledTimer);
    nahledTimer = setTimeout(spustNahled, zpozdeni);
  }

  const nactiObrazek = (img, base64) =>
    new Promise((ok, ko) => {
      img.onload = ok;
      img.onerror = () => ko(new Error("Náhled se nepodařilo zobrazit."));
      img.src = "data:image/jpeg;base64," + base64;
    });

  // Zvětšení náhledu: zoomMeritko = fyzické pixely obrazovky na pixel obrázku (1 = 1:1),
  // null = celá stránka. Úrovně nabízejí tlačítka lupy, Ctrl + kolečko a klávesy + − 0.
  const ZOOM_UROVNE = [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4];
  let zoomMeritko = null;

  function meritkoCeleStranky() {
    const po = $("#img-po");
    if (!po.naturalWidth) return 1;
    const cmp = $("#cmp");
    const bylo = cmp.classList.contains("zoom");
    const sirka = po.style.width;
    cmp.classList.remove("zoom");
    po.style.width = "";
    const meritko = (po.clientWidth * window.devicePixelRatio) / po.naturalWidth;
    po.style.width = sirka;
    if (bylo) cmp.classList.add("zoom");
    return meritko || 1;
  }

  function pouzijZoom() {
    const cmp = $("#cmp");
    const po = $("#img-po");
    const zoom = zoomMeritko !== null && po.naturalWidth > 0;
    cmp.classList.toggle("zoom", zoom);
    po.style.width = zoom ? `${(po.naturalWidth * zoomMeritko) / window.devicePixelRatio}px` : "";
    po.style.height = "auto";
    zmerPlatnoRetuse();
    const akt = zoomMeritko ?? meritkoCeleStranky();
    $("#btn-zoom-fit").textContent = zoomMeritko === null ? "Celá stránka" : `${Math.round(zoomMeritko * 100)} %`;
    $("#btn-zoom-minus").disabled = zoomMeritko === null;
    $("#btn-zoom-plus").disabled = akt >= ZOOM_UROVNE[ZOOM_UROVNE.length - 1];
  }

  function dalsiUrovenZoomu(smer) {
    const fit = meritkoCeleStranky();
    const akt = zoomMeritko ?? fit;
    if (smer > 0) return ZOOM_UROVNE.find((u) => u > akt * 1.02) ?? akt;
    const nizsi = [...ZOOM_UROVNE].reverse().find((u) => u < akt * 0.98);
    return nizsi === undefined || nizsi <= fit * 1.02 ? null : nizsi;
  }

  // Změní zvětšení tak, aby bod pod kotvou (výchozí střed okna náhledu) zůstal na místě.
  function nastavZoom(novy, kotva) {
    if ($("#cmp").hidden) return;
    const okno = $(".viewer");
    const cmp = $("#cmp");
    const or = okno.getBoundingClientRect();
    const ax = kotva?.clientX ?? or.left + or.width / 2;
    const ay = kotva?.clientY ?? or.top + or.height / 2;
    const r0 = cmp.getBoundingClientRect();
    const fx = r0.width ? omez((ax - r0.left) / r0.width, 0, 1) : 0.5;
    const fy = r0.height ? omez((ay - r0.top) / r0.height, 0, 1) : 0.5;
    zoomMeritko = novy;
    pouzijZoom();
    const r1 = cmp.getBoundingClientRect();
    okno.scrollLeft += r1.left + fx * r1.width - ax;
    okno.scrollTop += r1.top + fy * r1.height - ay;
  }

  function zmerPlatnoRetuse() {
    const po = $("#img-po");
    const cv = $("#cv-retus");
    cv.width = Math.max(1, po.clientWidth);
    cv.height = Math.max(1, po.clientHeight);
  }

  let busyCasovac = null;
  function nastavBusy(zobrazit) {
    clearTimeout(busyCasovac);
    const b = $("#nahled-busy");
    if (!zobrazit) { b.hidden = true; return; }
    busyCasovac = setTimeout(() => { b.hidden = false; }, 150); // rychlý náhled nebliká
  }

  async function spustNahled() {
    if (aktualniId == null) { zobrazPrazdny(); return; }
    nahledAbort?.abort();
    const ctrl = new AbortController();
    nahledAbort = ctrl;
    const seq = ++nahledSeq;
    nastavBusy(true);
    try {
      const d = await post("/api/preview", { id: aktualniId, list: aktList, ...nastaveni() }, ctrl.signal);
      if (seq !== nahledSeq) return;
      await Promise.all([nactiObrazek($("#img-po"), d.po), nactiObrazek($("#img-pred"), d.pred)]);
      if (seq !== nahledSeq) return;
      $("#nahled-prazdny").hidden = true;
      $("#cmp").hidden = false;
      pouzijZoom();

      const segList = $("#seg-list");
      segList.hidden = d.pocet_listu < 2;
      if (Number.isInteger(d.list)) aktList = d.list;
      segList.querySelectorAll("button").forEach((b) => {
        const on = +b.dataset.list === d.list;
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", String(on));
      });

      retusPocet = d.retus;
      vykresliNastroje();

      const s = d.statistiky;
      $("#stat").textContent = d.original
        ? "Stránka je zařazena bez čištění (originál)."
        : s.deska
        ? "Rozpoznána deska nebo tmavá strana – ponechána v původním stavu (volbu vypnete v bodě 4)."
        : `Rozlišení: ${s.dpi_cisteni} DPI${d.dpi_odhad ? " (odhad z rozměrů)" : ""} | ` +
          `Posun žluté (B): ${s.posun_zlute_b} | Chráněné ilustrace: ${s.podil_ilustraci_procenta} % | ` +
          `Náklon: ${s.uhel_deskew}°`;
    } catch (e) {
      if (e.name === "AbortError" || seq !== nahledSeq) return;
      if (/neexistuje/i.test(e.message)) {  // stránka mezitím zmizela: jen obnovit seznam
        nactiStav({ nahled: true }).catch(() => {});
        return;
      }
      $("#stat").textContent = `Chyba náhledu: ${e.message}`;
    } finally {
      if (seq === nahledSeq) nastavBusy(false);
    }
  }

  function jdiNaStranu(posun) {
    const i = indexAktualni();
    const novy = stav.strany[omez(i + posun, 0, stav.strany.length - 1)];
    if (!novy || novy.id === aktualniId) return;
    vyberStranu(novy.id);
  }

  // dělicí čára PŘED / PO
  function polohaDelice(procenta) {
    const p = omez(procenta, 0, 100);
    $("#cmp").style.setProperty("--x", `${p}%`);
    const d = $("#delic");
    const cele = Math.round(p);
    d.setAttribute("aria-valuenow", String(cele));
    d.setAttribute("aria-valuetext", `${cele} %: vlevo originál, vpravo vyčištěná stránka`);
  }

  function nastavDelic(ev) {
    if (retusAktivni) return;
    const r = $("#cmp").getBoundingClientRect();
    if (!r.width) return;
    polohaDelice(((ev.clientX - r.left) / r.width) * 100);
  }

  function klavesyDelice(e) {
    if (retusAktivni) return;
    const akt = parseFloat($("#delic").getAttribute("aria-valuenow"));
    const krok = e.shiftKey ? 10 : 2;
    const mapa = {
      ArrowLeft: akt - krok, ArrowRight: akt + krok, ArrowDown: akt - krok, ArrowUp: akt + krok,
      PageDown: akt - 10, PageUp: akt + 10, Home: 0, End: 100, Enter: 50,
    };
    if (!(e.key in mapa)) return;
    e.preventDefault();
    e.stopPropagation(); // šipky by jinak přepnuly stránku
    polohaDelice(mapa[e.key]);
  }

  // ---------------------------------------------------------------- výjimky stránek
  async function nastavVyjimku(zmena) {
    if (!cile().length || exportBezi()) return;
    try {
      await post("/api/pages/override", { ids: cile(), ...zmena });
      await nactiStav({ nahled: true });
    } catch (e) { $("#stat").textContent = e.message; }
  }

  // ---------------------------------------------------------------- retuš
  function nastavRetus(zapnout) {
    retusAktivni = zapnout;
    const cmp = $("#cmp");
    cmp.classList.toggle("retus", zapnout);
    polohaDelice(zapnout ? 0 : 50); // při retuši jen vyčištěná verze
    zmerPlatnoRetuse();
    vykresliNastroje();
  }

  function propojRetus() {
    const cv = $("#cv-retus");
    const ctx = cv.getContext("2d");
    let kresli = false;
    let body = [];
    const polomerNorm = () => +$("#sl-stetec").value * 0.0025; // podíl šířky stránky

    function vykresliTah() {
      ctx.clearRect(0, 0, cv.width, cv.height);
      if (!body.length) return;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.strokeStyle = "rgba(255, 40, 40, 0.45)";
      ctx.fillStyle = "rgba(255, 40, 40, 0.45)";
      ctx.lineWidth = 2 * polomerNorm() * cv.width;
      ctx.beginPath();
      body.forEach(([x, y], i) => (i ? ctx.lineTo(x * cv.width, y * cv.height) : ctx.moveTo(x * cv.width, y * cv.height)));
      ctx.stroke();
      if (body.length === 1) {
        ctx.beginPath();
        ctx.arc(body[0][0] * cv.width, body[0][1] * cv.height, polomerNorm() * cv.width, 0, 2 * Math.PI);
        ctx.fill();
      }
    }
    function pridejBod(e) {
      const r = cv.getBoundingClientRect();
      const x = omez((e.clientX - r.left) / r.width, 0, 1);
      const y = omez((e.clientY - r.top) / r.height, 0, 1);
      const posl = body[body.length - 1];
      if (posl && Math.hypot((x - posl[0]) * r.width, (y - posl[1]) * r.height) < 2) return;
      body.push([x, y]);
      vykresliTah();
    }
    async function odesliTah() {
      if (!body.length || aktualniId == null) return;
      let k = body;
      if (k.length > 3000) { const krok = Math.ceil(k.length / 3000); k = k.filter((_, i) => i % krok === 0); }
      body = [];
      const cilId = aktualniId;
      try {
        await post("/api/retus", { id: cilId, list: aktList, tah: { r: polomerNorm(), body: k } });
        await nactiStav();
        if (aktualniId === cilId) await spustNahled();
      } catch (e) { $("#stat").textContent = e.message; }
      finally { ctx.clearRect(0, 0, cv.width, cv.height); }
    }

    cv.addEventListener("pointerdown", (e) => {
      if (!retusAktivni || e.button !== 0) return;
      cv.setPointerCapture(e.pointerId);
      kresli = true;
      body = [];
      pridejBod(e);
    });
    cv.addEventListener("pointermove", (e) => {
      if (kresli) { pridejBod(e); return; }
      if (!retusAktivni) return;
      // náhled velikosti štětce před kliknutím
      const r = cv.getBoundingClientRect();
      const x = omez((e.clientX - r.left) / r.width, 0, 1);
      const y = omez((e.clientY - r.top) / r.height, 0, 1);
      ctx.clearRect(0, 0, cv.width, cv.height);
      ctx.strokeStyle = "rgba(255, 40, 40, 0.7)";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(x * cv.width, y * cv.height, polomerNorm() * cv.width, 0, 2 * Math.PI);
      ctx.stroke();
    });
    cv.addEventListener("pointerleave", () => { if (!kresli) ctx.clearRect(0, 0, cv.width, cv.height); });
    cv.addEventListener("pointerup", () => { if (kresli) { kresli = false; odesliTah(); } });
    cv.addEventListener("pointercancel", () => { kresli = false; body = []; ctx.clearRect(0, 0, cv.width, cv.height); });

    $("#btn-retus").addEventListener("click", () => nastavRetus(!retusAktivni));
    $("#btn-retus-hotovo").addEventListener("click", () => nastavRetus(false));
    $("#sl-stetec").addEventListener("input", (e) => {
      $("#out-stetec").textContent = e.target.value;
      e.target.setAttribute("aria-valuetext", e.target.value);
    });
    $("#btn-retus-zpet").addEventListener("click", async () => {
      try { await post("/api/retus/zpet", { id: aktualniId, list: aktList }); await nactiStav(); spustNahled(); }
      catch (e) { $("#stat").textContent = e.message; }
    });
    $("#btn-retus-smazat").addEventListener("click", async () => {
      try { await post("/api/retus/smazat", { id: aktualniId, list: aktList }); await nactiStav(); spustNahled(); }
      catch (e) { $("#stat").textContent = e.message; }
    });
    window.addEventListener("resize", zmerPlatnoRetuse);
  }

  // ---------------------------------------------------------------- ruční rohy listu
  function propojRohy() {
    const okno = $("#rohy-okno");
    const img = $("#img-rohy");
    const cv = $("#cv-rohy");
    const ctx = cv.getContext("2d");
    let body = []; // [[x, y], ...] normalizované 0–1 vůči původnímu snímku
    let tazeny = -1;

    function vykresli() {
      const r = img.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      cv.width = Math.max(1, Math.round(r.width * dpr));
      cv.height = Math.max(1, Math.round(r.height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, r.width, r.height);
      const px = body.map(([x, y]) => [x * r.width, y * r.height]);
      if (px.length > 1) {
        ctx.strokeStyle = "rgba(255, 40, 40, 0.9)";
        ctx.lineWidth = 2;
        ctx.beginPath();
        px.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
        if (px.length === 4) ctx.closePath();
        ctx.stroke();
      }
      px.forEach(([x, y], i) => {
        ctx.fillStyle = "rgba(255, 40, 40, 0.95)";
        ctx.beginPath();
        ctx.arc(x, y, 7, 0, 2 * Math.PI);
        ctx.fill();
        ctx.fillStyle = "#fff";
        ctx.font = "11px sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(String(i + 1), x, y + 4);
      });
      $("#btn-rohy-pouzit").disabled = body.length !== 4;
      $("#rohy-napoveda").textContent = body.length < 4
        ? `Klikněte na rohy listu (${body.length}/4); body lze přetáhnout.`
        : "Rohy jsou zadány. Upravte je tažením, nebo klepněte na „Použít rohy“.";
    }
    const poloha = (e) => {
      const r = img.getBoundingClientRect();
      return [omez((e.clientX - r.left) / r.width, 0, 1), omez((e.clientY - r.top) / r.height, 0, 1)];
    };
    const nejblizsi = (e) => {
      const r = img.getBoundingClientRect();
      let nej = -1;
      let nejD = 14;
      body.forEach(([x, y], i) => {
        const d = Math.hypot(x * r.width - (e.clientX - r.left), y * r.height - (e.clientY - r.top));
        if (d < nejD) { nej = i; nejD = d; }
      });
      return nej;
    };

    async function otevri() {
      if (aktualniId == null || exportBezi()) return;
      if (retusAktivni) nastavRetus(false);
      nastavBusy(true);
      try {
        const d = await post("/api/preview", { id: aktualniId, list: 0, syrove: true, ...nastaveni() });
        await nactiObrazek(img, d.pred);
        body = (d.rohy || []).map((b) => [b[0], b[1]]);
        rohyOtevreno = true;
        okno.hidden = false;
        $("#btn-rohy").classList.add("on");
        vykresli();
      } catch (e) { $("#stat").textContent = e.message; }
      finally { nastavBusy(false); }
    }
    function zavri() {
      rohyOtevreno = false;
      okno.hidden = true;
      vykresliNastroje();
    }
    async function ulozRohy(rohy) {
      if (aktualniId == null) return;
      try {
        await post("/api/pages/override", { ids: [aktualniId], rohy });
        await nactiStav();
        zavri();
        await spustNahled();
      } catch (e) { $("#stat").textContent = e.message; }
    }

    cv.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const i = nejblizsi(e);
      if (i >= 0) { tazeny = i; cv.setPointerCapture(e.pointerId); return; }
      if (body.length < 4) { body.push(poloha(e)); vykresli(); }
    });
    cv.addEventListener("pointermove", (e) => {
      if (tazeny < 0) return;
      body[tazeny] = poloha(e);
      vykresli();
    });
    cv.addEventListener("pointerup", () => { tazeny = -1; });
    cv.addEventListener("pointercancel", () => { tazeny = -1; });
    window.addEventListener("resize", () => { if (rohyOtevreno) vykresli(); });

    $("#btn-rohy").addEventListener("click", () => (rohyOtevreno ? zavri() : otevri()));
    $("#btn-rohy-zavrit").addEventListener("click", zavri);
    $("#btn-rohy-znovu").addEventListener("click", () => { body = []; vykresli(); });
    $("#btn-rohy-pouzit").addEventListener("click", () => ulozRohy(body));
    $("#btn-rohy-smazat").addEventListener("click", () => ulozRohy(null));
  }

  // ---------------------------------------------------------------- předvolby
  const KLICE_PRESETU = {
    odzlouteni: "#sl-odzlouteni", jas: "#sl-jas", jadro: "#sl-jadro", bleed: "#sl-bleed", prah: "#sl-prah",
    ilustrace: "#sl-ilustrace",
    dvoustrany: "#chk-dvoustrany", deskew: "#chk-deskew", cernobile: "#chk-cernobile",
    narovnat: "#chk-narovnat", desky: "#chk-desky", steny: "#chk-steny",
  };

  function hodnotyPresetu() {
    const v = {};
    for (const [klic, sel] of Object.entries(KLICE_PRESETU)) {
      const el = $(sel);
      v[klic] = el.type === "checkbox" ? el.checked : +el.value;
    }
    return v;
  }

  function aplikujPreset(h) {
    // starší vlastní předvolby tyto klíče neobsahují
    if (!("ilustrace" in h)) h = { ...h, ilustrace: 0 };
    if (!("narovnat" in h)) h = { ...h, narovnat: true };
    if (!("desky" in h)) h = { ...h, desky: true };
    if (!("steny" in h)) h = { ...h, steny: true };
    for (const [klic, sel] of Object.entries(KLICE_PRESETU)) {
      if (!(klic in h)) continue;
      const el = $(sel);
      if (el.type === "checkbox") el.checked = !!h[klic];
      else { el.value = h[klic]; el.dispatchEvent(new Event("input")); }
    }
    naplanujNahled(100);
  }

  function naplnPresety(vybrany = "") {
    const sel = $("#sel-preset");
    sel.replaceChildren(new Option("— vyberte předvolbu —", ""));
    const skupina = (popisek, mapa, predpona) => {
      const klice = Object.keys(mapa);
      if (!klice.length) return;
      const g = document.createElement("optgroup");
      g.label = popisek;
      for (const k of klice) g.append(new Option(k, predpona + k));
      sel.append(g);
    };
    skupina("Vestavěné", presety.vestavene, "v:");
    skupina("Vlastní", presety.vlastni, "u:");
    sel.value = vybrany;
    $("#btn-preset-smaz").disabled = !sel.value.startsWith("u:");
  }

  async function nactiPresety() {
    try { presety = await api("/api/presety"); naplnPresety(); }
    catch (e) { $("#stat").textContent = e.message; }
  }

  function propojPresety() {
    $("#sel-preset").addEventListener("change", (e) => {
      const hodnota = e.target.value;
      $("#btn-preset-smaz").disabled = !hodnota.startsWith("u:");
      if (!hodnota) return;
      const mapa = hodnota.startsWith("v:") ? presety.vestavene : presety.vlastni;
      aplikujPreset(mapa[hodnota.slice(2)]);
    });
    $("#btn-preset-uloz").addEventListener("click", async () => {
      const nazev = ((await zobrazDialog("Název předvolby:", { vstup: true })) || "").trim();
      if (!nazev) return;
      const tl = $("#btn-preset-uloz");
      tl.disabled = true;
      try {
        presety = await post("/api/presety/uloz", { nazev, hodnoty: hodnotyPresetu() });
        naplnPresety("u:" + nazev);
      } catch (e) { await upozorni(e.message); }
      finally { tl.disabled = false; }
    });
    $("#btn-preset-smaz").addEventListener("click", async () => {
      const hodnota = $("#sel-preset").value;
      if (!hodnota.startsWith("u:")) return;
      if (!(await potvrd(`Smazat předvolbu „${hodnota.slice(2)}“?`))) return;
      const tl = $("#btn-preset-smaz");
      tl.disabled = true;
      try {
        presety = await post("/api/presety/smazat", { nazev: hodnota.slice(2) });
        naplnPresety();
      } catch (e) { await upozorni(e.message); }
      finally { tl.disabled = !$("#sel-preset").value.startsWith("u:"); }
    });
  }

  // ---------------------------------------------------------------- OCR
  const JAZYKY = {
    ces: "Čeština", deu: "Němčina", deu_frak: "Fraktura (něm.)", frk: "Fraktura", lat: "Latina", eng: "Angličtina",
    slk: "Slovenština", pol: "Polština", fra: "Francouzština", ita: "Italština", spa: "Španělština", rus: "Ruština",
  };
  let ocrVykresleno = "";

  function vykresliOcr() {
    const klic = JSON.stringify(stav.ocr);
    if (klic === ocrVykresleno) return;
    ocrVykresleno = klic;
    $("#ocr-blok").hidden = !stav.ocr.dostupne;
    $("#ocr-neni").hidden = stav.ocr.dostupne;
    const box = $("#ocr-jazyky");
    box.replaceChildren();
    const vychozi = stav.ocr.jazyky.includes("ces") ? "ces" : stav.ocr.jazyky[0];
    for (const j of stav.ocr.jazyky) {
      const lab = document.createElement("label");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = j;
      cb.checked = j === vychozi;
      lab.append(cb, document.createTextNode(JAZYKY[j] || j));
      box.append(lab);
    }
  }

  const vybraneJazykyOcr = () =>
    $("#chk-ocr").checked
      ? [...$("#ocr-jazyky").querySelectorAll("input:checked")].map((i) => i.value)
      : [];

  // ---------------------------------------------------------------- export
  function procenta(e) {
    if (e.stav === "hotovo") return 100;
    if (!e.celkem) return 0;
    return e.aktualni < e.celkem ? Math.floor((e.aktualni / e.celkem) * 95) : 96;
  }

  function vykresliExport(e) {
    const stavEl = $("#export-stav");
    const pg = $("#pg");
    const bezi = e.stav === "bezi";

    $("#btn-export").hidden = bezi;
    $("#btn-zrusit").hidden = !bezi;
    if (!bezi) {
      $("#btn-zrusit").disabled = false;
      $("#btn-zrusit").textContent = "Zrušit export";
    }
    pg.hidden = !bezi && e.stav !== "hotovo";
    pg.value = procenta(e);
    $("#btn-stahnout").hidden = e.stav !== "hotovo";
    podpisVysledku = e.stav === "hotovo" ? podpisStavu() : null;
    $("#varovani").hidden = true;

    if (bezi) {
      videlBezi = true;
      nastavStatus(stavEl, e.zprava + (e.zbyva_s != null ? ` – zbývá asi ${formatCas(e.zbyva_s)}` : ""));
    } else if (e.stav === "hotovo") {
      nastavStatus(stavEl, `Hotovo: ${e.pocet_stran} stran.`, "ok");
      if (e.varovani && e.varovani.length) {
        const det = $("#varovani");
        det.hidden = false;
        det.querySelector("summary").textContent =
          `Pozor: u ${e.varovani.length} položek nastal problém (případně použit nevyčištěný originál)`;
        det.querySelector("ul").replaceChildren(
          ...e.varovani.slice(0, 50).map((t) => Object.assign(document.createElement("li"), { textContent: t })));
      }
      if (videlBezi) { videlBezi = false; stahniPdf(); }
    } else if (e.stav === "chyba") {
      nastavStatus(stavEl, `Zpracování selhalo: ${e.chyba}`, "chyba");
    } else if (e.stav === "zruseno") {
      nastavStatus(stavEl, "Export byl zrušen, žádné PDF nebylo vytvořeno.");
    } else {
      nastavStatus(stavEl, "");
    }
    stav.export = e;
    vykresliSeznam();
    vykresliNastroje();
  }

  // Stažení: přístupový token nikdy nejde do URL. Server vydá jednorázový lístek
  // s platností 60 s a teprve ten se použije v odkazu ke stažení.
  async function stahniPdf() {
    try {
      const { listek } = await post("/api/export/listek");
      const nazev = $("#in-nazev").value.trim() || "vycistena_kniha.pdf";
      const a = document.createElement("a");
      a.href = `/api/export/download?listek=${encodeURIComponent(listek)}&jmeno=${encodeURIComponent(nazev)}`;
      a.download = "";
      document.body.append(a);
      a.click();
      a.remove();
    } catch (e) {
      nastavStatus($("#export-stav"), e.message, "chyba");
    }
  }

  function zacniPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(dotazNaExport, 500);
    dotazNaExport();
  }

  async function dotazNaExport() {
    try {
      const e = await api("/api/export/status");
      vykresliExport(e);
      if (e.stav !== "bezi") { clearInterval(pollTimer); pollTimer = null; }
    } catch (err) {
      nastavStatus($("#export-stav"), err.message, "chyba");
    }
  }

  async function spustExport() {
    const ocrJazyky = vybraneJazykyOcr();
    if ($("#chk-ocr").checked && ocrJazyky.length === 0) {
      nastavStatus($("#export-stav"), "Vyberte alespoň jeden jazyk pro OCR, nebo volbu OCR vypněte.", "chyba");
      return;
    }
    try {
      $("#btn-export").disabled = true;
      await post("/api/export", {
        ...nastaveni(),
        sjednotit: $("#chk-sjednotit").checked,
        nazev_dila: $("#in-nazev-dila").value,
        autor: $("#in-autor").value,
        rok: $("#in-rok").value,
        ocr: ocrJazyky,
      });
      videlBezi = true;
      vykresliExport({ stav: "bezi", aktualni: 0, celkem: 0, zprava: "Inicializuji..." });
      zacniPolling();
    } catch (e) {
      nastavStatus($("#export-stav"), e.message, "chyba");
      $("#btn-export").disabled = !stav.celkem;
    }
  }

  // ---------------------------------------------------------------- ovládací prvky
  function omezCislo(el) {
    let v = parseInt(el.value, 10);
    if (!Number.isFinite(v)) v = +el.defaultValue;
    el.value = omez(v, +el.min, +el.max); // v poli nezůstane neplatná hodnota (např. 9999)
  }

  function propojOvladani() {
    document.querySelectorAll("label.sl").forEach((lab) => {
      const input = lab.querySelector("input");
      const out = lab.querySelector("output");
      // <output> je „označitelný“ prvek, proto by ho prohlížeč bral jako cíl popisku místo
      // posuvníku; název posuvníku se tedy nastaví výslovně
      const nazevPosuvniku = (lab.querySelector("span")?.firstChild?.textContent || "").trim();
      if (nazevPosuvniku) input.setAttribute("aria-label", nazevPosuvniku);
      const aktualizuj = () => {
        out.textContent = input.value + (input.dataset.jednotka || "");
        input.setAttribute("aria-valuetext", out.textContent);
      };
      aktualizuj();
      input.addEventListener("input", () => { aktualizuj(); naplanujNahled(); });
    });
    ["#chk-dvoustrany", "#chk-orez", "#chk-narovnat", "#chk-deskew", "#chk-desky", "#chk-steny", "#chk-cernobile"].forEach((sel) =>
      $(sel).addEventListener("change", () => naplanujNahled(100)));
    ["#in-dpi", "#in-kvalita"].forEach((sel) =>
      $(sel).addEventListener("change", () => { omezCislo($(sel)); naplanujNahled(100); }));
    $("#chk-ocr").addEventListener("change", (e) => { $("#ocr-jazyky").hidden = !e.target.checked; });

    $("#btn-zoom-plus").addEventListener("click", () => nastavZoom(dalsiUrovenZoomu(1)));
    $("#btn-zoom-minus").addEventListener("click", () => nastavZoom(dalsiUrovenZoomu(-1)));
    $("#btn-zoom-fit").addEventListener("click", () => nastavZoom(null));
    $("#btn-zoom-1").addEventListener("click", () => nastavZoom(1));
    $(".viewer").addEventListener("wheel", (e) => {
      if (!(e.ctrlKey || e.metaKey) || $("#cmp").hidden) return;
      e.preventDefault();
      nastavZoom(dalsiUrovenZoomu(e.deltaY < 0 ? 1 : -1), { clientX: e.clientX, clientY: e.clientY });
    }, { passive: false });

    $("#btn-vychozi").addEventListener("click", () => {
      // metadata knihy a název souboru se nemažou, resetují se jen parametry zpracování
      const zachovat = new Set(["in-nazev-dila", "in-autor", "in-rok", "in-nazev"]);
      document.querySelectorAll(".panel input").forEach((el) => {
        if (zachovat.has(el.id)) return;
        if (el.type === "checkbox") el.checked = el.defaultChecked;
        else if (el.type !== "file") el.value = el.defaultValue;
        el.dispatchEvent(new Event(el.type === "range" ? "input" : "change"));
      });
      $("#sel-preset").value = "";
      $("#btn-preset-smaz").disabled = true;
    });

    // navigace
    $("#sl-strana").addEventListener("input", (e) => {
      const s = stav.strany[+e.target.value - 1];
      if (s) vyberStranu(s.id);
    });
    $("#btn-prev").addEventListener("click", () => jdiNaStranu(-1));
    $("#btn-next").addEventListener("click", () => jdiNaStranu(1));
    document.addEventListener("keydown", (e) => {
      if (document.body.dataset.karta === "zlom") return; // klávesy patří kartě Knihařský zlom
      const t = e.target;
      if (t instanceof HTMLInputElement || t instanceof HTMLTextAreaElement || t instanceof HTMLSelectElement) return;
      if (e.key === "ArrowLeft" || e.key === "ArrowUp") { e.preventDefault(); jdiNaStranu(-1); }
      if (e.key === "ArrowRight" || e.key === "ArrowDown") { e.preventDefault(); jdiNaStranu(1); }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a" && stav.strany.length) {
        e.preventDefault();
        vybrane = new Set(stav.strany.map((p) => p.id));
        if (retusAktivni) nastavRetus(false);
        vykresliNastroje();
        oznacRadky();
        return;
      }
      if (e.key === "Escape" && rohyOtevreno) { $("#btn-rohy-zavrit").click(); return; }
      if (e.key === "Escape" && retusAktivni) { nastavRetus(false); return; }
      if (!e.ctrlKey && !e.metaKey && !e.altKey && !$("#dlg").open) {
        if (e.key === "+" || e.key === "=") { e.preventDefault(); nastavZoom(dalsiUrovenZoomu(1)); return; }
        if (e.key === "-" || e.key === "_") { e.preventDefault(); nastavZoom(dalsiUrovenZoomu(-1)); return; }
        if (e.key === "0") { e.preventDefault(); nastavZoom(null); return; }
      }
      if (e.key === "Delete") {
        if (exportBezi() || t.isContentEditable) return;
        smazStrany(cile());
      }
    });
    $("#seg-list").addEventListener("click", (e) => {
      const b = e.target.closest("button[data-list]");
      if (!b) return;
      aktList = +b.dataset.list;
      naplanujNahled(50);
    });

    // nástroje stránky
    const hromadnyPrepinac = (klic) => {
      const vybraneStrany = stav.strany.filter((p) => cile().includes(p.id));
      const vsechnyZapnute = vybraneStrany.length > 0 && vybraneStrany.every((p) => p[klic]);
      nastavVyjimku({ [klic]: !vsechnyZapnute });
    };
    $("#btn-nedelit").addEventListener("click", () => hromadnyPrepinac("nedelit"));
    $("#btn-original").addEventListener("click", () => hromadnyPrepinac("original"));
    $("#btn-puvodni-ilustrace").addEventListener("click", () => hromadnyPrepinac("puvodni_ilustrace"));
    const otoc = async (uhel) => {
      const sRetusi = stav.strany.filter((p) => cile().includes(p.id) && p.retus).length;
      if (sRetusi > 0 && !(await potvrd(
        `Otočením se zruší retuš na stránkách, kde už je provedená (${sRetusi}), protože by po otočení neseděla. Pokračovat?`))) return;
      nastavVyjimku({ otocit_o: uhel });
    };
    $("#btn-seznam-otocit-l").addEventListener("click", () => otoc(-90));
    $("#btn-seznam-otocit-p").addEventListener("click", () => otoc(90));
    $("#btn-mini-mensi").addEventListener("click", () => nastavMiniVelikost(miniStupen - 1));
    $("#btn-mini-vetsi").addEventListener("click", () => nastavMiniVelikost(miniStupen + 1));
    nastavMiniVelikost(miniStupen);
    $("#btn-otocit-l").addEventListener("click", () => otoc(-90));
    $("#btn-otocit-p").addEventListener("click", () => otoc(90));

    // dělicí čára
    const cmp = $("#cmp");
    cmp.addEventListener("pointerdown", (e) => {
      if (retusAktivni) return;
      cmp.setPointerCapture(e.pointerId);
      nastavDelic(e);
    });
    // fokus až po puštění tlačítka (při stisku by ho prohlížeč vrátil na <body>)
    cmp.addEventListener("pointerup", () => { if (!retusAktivni) $("#delic").focus({ preventScroll: true }); });
    $("#delic").addEventListener("keydown", klavesyDelice);
    cmp.addEventListener("pointermove", (e) => { if (!retusAktivni && cmp.hasPointerCapture(e.pointerId)) nastavDelic(e); });

    // soubory
    $("#btn-soubory").addEventListener("click", () => $("#in-soubory").click());
    $("#btn-slozka").addEventListener("click", () => $("#in-slozka").click());
    $("#in-soubory").addEventListener("change", (e) => { nahrajSoubory(zVstupu(e.target)); e.target.value = ""; });
    $("#in-slozka").addEventListener("change", (e) => { nahrajSoubory(zVstupu(e.target)); e.target.value = ""; });
    $("#btn-vymazat").addEventListener("click", vymazVse);
    $("#btn-smazat-vybrane").addEventListener("click", () => smazStrany(cile()));

    const dz = $("#dropzone");
    dz.addEventListener("dragover", (e) => {
      if (tazene.length) return; // přetahování stránek v seznamu není nahrávání souborů
      e.preventDefault();
      dz.classList.add("nad");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("nad"));
    dz.addEventListener("drop", async (e) => {
      e.preventDefault();
      dz.classList.remove("nad");
      if (tazene.length) return;
      nahrajSoubory(await souboryZDrop(e));
    });
    dz.addEventListener("keydown", (e) => {
      if (e.target === dz && (e.key === "Enter" || e.key === " ")) {
        e.preventDefault();
        $("#in-soubory").click();
      }
    });
    // soubory lze pustit kamkoli do okna (jinak by je prohlížeč otevřel a opustil aplikaci)
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("drop", async (e) => {
      const obslouzeno = e.defaultPrevented; // dropzona už soubory zpracovala
      e.preventDefault();
      if (document.body.dataset.karta === "zlom") return; // na kartě zlomu se nahrává jen vlastní PDF
      if (obslouzeno || tazene.length || !e.dataTransfer?.types?.includes("Files")) return;
      nahrajSoubory(await souboryZDrop(e));
    });

    document.addEventListener("input", zneplatniVysledek);
    document.addEventListener("change", zneplatniVysledek);

    // export
    $("#btn-export").addEventListener("click", spustExport);
    $("#btn-stahnout").addEventListener("click", stahniPdf);
    $("#btn-zrusit").addEventListener("click", async () => {
      const tl = $("#btn-zrusit");
      tl.disabled = true;
      tl.textContent = "Ruším export…";
      try {
        await post("/api/export/cancel");
      } catch (e) {
        nastavStatus($("#export-stav"), e.message, "chyba");
        tl.disabled = false;
        tl.textContent = "Zrušit export";
      }
    });

    // ukončení programu
    $("#btn-konec").addEventListener("click", async () => {
      if (!(await potvrd("Opravdu ukončit program? Nahrané soubory budou smazány z dočasné složky."))) return;
      try { await post("/api/shutdown"); } catch { /* server se už ukončuje */ }
      const p = document.createElement("p");
      p.className = "konec";
      p.textContent = "Program byl ukončen. Toto okno můžete zavřít.";
      document.body.replaceChildren(p);
    });
  }

  // ---------------------------------------------------------------- start
  function hlidejSpojeni() {
    let selhani = 0;
    setInterval(async () => {
      try {
        await api("/api/ping");
        if (selhani) { selhani = 0; $("#banner").hidden = true; }
      } catch {
        if (++selhani >= 2) {
          $("#banner").textContent = "Spojení s programem bylo ztraceno. Pravděpodobně byl ukončen – spusťte ho znovu.";
          $("#banner").hidden = false;
        }
      }
    }, 5000);
    api("/api/ping").catch(() => {});
  }

  propojOvladani();
  propojPretahovani();
  propojRetus();
  propojRohy();
  propojPresety();
  hlidejSpojeni();
  nactiPresety();
  nactiStav({ nahled: true }).catch((e) => {
    $("#banner").textContent = e.message;
    $("#banner").hidden = false;
  });
})();
