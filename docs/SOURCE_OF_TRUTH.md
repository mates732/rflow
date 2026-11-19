---
title: "R FLOW — centrální zdroj pravdy"
version: "1.0-draft"
last_updated: "2026-11-17"
approval_status: pending_human_review
verification_status: unverified
responsible_person: "unassigned — confirm privately"
validity_limit: "Draft only; not approved as customer-facing or operational authority"
---

# R FLOW — centrální zdroj pravdy

## 1. Účel, stav a hranice tohoto dokumentu

Tento dokument je navržen jako centrální přehled projektu. Shrnuje architekturu
R FLOW, obchodní pravidla pro produkt recepce.tech, bezpečnostní zásady,
hranice ověřených schopností a známý stav projektu. Deset původních detailních
znalostních témat je zachováno jako historický přehled v části 8; jejich
původní soubory již v projektu nejsou.

**Tento dokument dosud není lidsky schválený ani nezávisle ověřený.**
Všech deset obchodních knowledge candidates bylo před odstraněním ve stavu
`pending_human_review` / `unverified`; žádný z nich nebyl automaticky aktivní
znalostí pro zákaznické odpovědi. Jejich soubory byly následně odstraněny.
Aktuální importer povoluje výhradně zachovaný soubor
[`skills/communication_knowledge.local.md`](../skills/communication_knowledge.local.md)
pro staging jednotlivých výňatků, které stále vyžadují lidské schválení.
Tento dokument není v ingestion allowlistu, neopravňuje k importu ani
schválení znalostí a nesmí se použít jako zákaznický podklad, dokud jej
oprávněná osoba nezkontroluje, neopraví a výslovně neschválí.

Dokument nerozhoduje o právním souladu, nezavádí ceny, smluvní podmínky,
termíny, produktové garance ani produkční oprávnění. **Při nejasnosti nebo
rozporu platí přísnější bezpečnostní omezení; činnost se pozastaví a věc se
předá člověku.**

## 2. Dva odlišné systémy

### R FLOW — interní obchodní a komunikační systém

R FLOW je lokální, operátorem řízená aplikace pro interní akvizici a správu
obchodní komunikace. Podporuje výzkum firem a kontaktů, kvalifikaci, přípravu
návrhů, Inbox, asistovanou práci s odpověďmi, Outbox, řízení oprávnění a
předání člověku. Je to nástroj provozovatele; není součástí nabídky virtuální
recepce a není produktem prodávaným zákazníkům.

R FLOW nezačíná práci autonomně: akvizice, synchronizace Inboxu, analýza,
návrh odpovědi a odeslání jsou oddělené, operátorem spouštěné činnosti.
Historický heartbeat a plánované denní workflow nejsou podporovaným runtime
modelem. Samotná existence kódu či konfiguračního přepínače neznamená, že je
funkce aktivní.

### recepce.tech — produkt nabízený zákazníkům

Produktovým záměrem recepce.tech jsou individuálně navržené virtuální asistenti,
zejména virtuální telefonické recepce pro zákaznickou komunikaci. Nejde o
R FLOW. Konkrétní řešení může podle zadání zahrnovat příchozí hovory, odpovědi
na schválené otázky, zjištění potřeb, záznam požadavku, lidské předání nebo
integrace. Každé takové tvrzení je nutné ověřit pro konkrétní implementaci.

**Tato codebase dokládá interní e-mailovou akviziční aplikaci, nikoli běžící
telefonickou recepci pro zákazníky.** Historická databázová migrace v29
obsahuje tabulku telephony eventů; sama o sobě nedokládá aktivní telefonní
runtime, operátora, SIM podporu ani nasazenou telefonní integraci. Kandidát
telefon/SIM je mimo e-mailový pilot.

## 3. Obchodní nabídka a pravidla

Všechny následující produktové a obchodní popisy vycházejí z dodaných
pracovních podkladů. Dokud je člověk nepotvrdí, jsou kandidátními tvrzeními,
ne schválenými fakty pro zákazníka.

### Produkt a přizpůsobení

- Nabídka se zaměřuje na virtuální asistenty, zejména telefonické recepce.
- Funkce závisejí na konkrétním zadání, konfiguraci a ověřené implementaci.
- Integrace, rezervace, CRM, interní systémy, SIM, technická kompatibilita,
  demo i individuální workflow se posuzují jednotlivě. Nesmí se slibovat jako
  dostupné bez důkazu pro daného zákazníka.
- Přínosy lze popisovat jen jako relevantní možnosti, nikoli jako zaručenou
  úsporu, nárůst tržeb, bezchybný provoz nebo náhradu zaměstnanců.
- Případová studie zůstává neověřená; bez oprávnění zákazníka ji nelze
  zveřejňovat ani používat jako referenci.

### Dvě možné formy spolupráce

**A — průběžná spolupráce.** Zachovat dosavadní obchodní model podle
autoritativních podkladů. Z pouhého názvu „průběžná“ nelze odvodit měsíční
platbu, paušál, délku závazku ani jiné podmínky.

**B — předplacený kredit.** Zákazník by si předem zakoupil kredit a cena
dohodnutých služeb, práce nebo rozvoje by se z něj postupně čerpala. Rozsah a
způsob čerpání se domlouvají podle potřeby; před zahájením další práce má
zákazník znát předpokládané čerpání.

Obě možnosti se představují neutrálně. Asistent může po schválení znalostí
stručně vysvětlit princip a zjistit, co zákazníkovi lépe vyhovuje. Nesmí sám
potvrdit, že některá varianta je dostupná, ani připravit či slíbit individuální
nabídku.

**Čeká na lidské potvrzení:** zda se obě varianty skutečně nabízejí; minimální
nebo dostupná výše kreditu; sazba či jiné oceňování; platnost; pravidla
čerpání; vrácení zůstatku; dobíjení; fakturace a platební podmínky. Neuvádět
ani neodhadovat žádné částky nebo podmínky. Konkrétní otázky eskalovat.

### Kvalifikace a obchodní postup

Kvalifikace má nejprve porozumět potřebám, nikoli tlačit na prodej. Zjišťuje
jen relevantní informace, například:

- jak zákazník nyní řeší příchozí hovory a opakující se dotazy;
- kde vzniká přerušení práce, nepřijatý hovor nebo neobsloužený požadavek;
- které služby či scénáře by virtuální recepce měla pokrýt;
- zda zákazník požaduje kalendář, rezervace, CRM, SIM nebo jiné propojení;
- u cenové poptávky rozsah služeb/úloh, přibližné měsíční minuty hovorů a
  případný požadavek na SMS; neopakovat otázky již zodpovězené.

Nákupní záměr, objem ani technickou potřebu nelze domýšlet. Položit nejvýše
jednu relevantní doplňující otázku v odpovědi; pokud chybí důležitá fakta,
zaznamenat je jako neznámá a předat člověku.

Pokud odpověď na zákaznickou otázku není přímo a úplně doložena aktuální
schválenou znalostí, je výsledkem vždy lidské předání. Nevytvářet ani
nestageovat zákaznický draft s neznámou odpovědí; konverzaci označit pro lidské
řešení a zachovat její historii.

Obchodní cesta:

1. Najít firmu a veřejně doložitelnou relevanci; před kontaktem zvlášť ověřit
   oprávnění a soulad s pravidly daného kanálu.
2. Kvalifikovat problém z dostupných důkazů a zákazníkových odpovědí.
3. Vytvořit personalizovaný návrh pouze z doložených faktů a schválených
   produktových znalostí.
4. Zpracovat příchozí zprávu s historií konverzace, deduplikovat ji a
   respektovat odmítnutí i suppression.
5. Odpovědět jen v mezích schválených informací; neznámé, cenové, právní,
   technické či individuální otázky předat člověku.
6. Návrh nechat člověkem zkontrolovat a schválit. Schválení obsahu samo o sobě
   nezakládá oprávnění kontaktovat příjemce.
7. Při skutečném předání zachovat relevantní historii a potřeby. Netvrdit
   zákazníkovi, že jej člověk už kontaktoval, dokud se to nestalo.

### Komunikace a námitky

Pro české zákazníky je výchozím stylem přirozená, profesionální a stručná
komunikace s formálním vykáním. Používat označení „virtuální asistent“,
„virtuální recepční“, „virtuální telefonická recepce“ nebo „automatizace
zákaznické komunikace“; neprezentovat produkt jako obecné „AI assistant“.
Respektovat odmítnutí, nepoužívat nátlak ani falešnou naléhavost a netvrdit
neověřené výsledky, reference, funkce, ceny či termíny.

U námitky nejprve uznat obavu a porozumět jí. Věcně vysvětlovat jen relevantní
ověřené možnosti. Nehádat se o konkurenci, neslibovat nahrazení recepční,
bezchybnou odpověď ani kompatibilitu. Opakovanou nebo závažnou námitku
předat člověku.

### Follow-up po čtyřech pracovních dnech

Pravidlo z pracovního návrhu je nejvýše **jeden** závěrečný, nenátlakový
follow-up po čtyřech českých pracovních dnech od skutečného odeslání prvního
kontaktu. Den odeslání se nepočítá; implementace vynechává víkendy a české
svátky. Follow-up se nesmí poslat po jakékoli odpovědi firmy, odmítnutí,
odhlášení, bounce, suppression ani při jiné čekající či nejisté zprávě.

V aktuálním kódu existuje pouze omezený opt-in workflow: vytvořit read-only
náhled, samostatně zkontrolovat obsah a kontext, schválit konkrétní Outbox
záznam a použít explicitní guarded send. Náhled sám nic nestageuje,
neschvaluje, neplánuje ani neposílá. **Automatický follow-up scheduler není
součástí současného R FLOW; follow-upy zůstávají vypnuté, dokud je oprávněný
člověk neschválí a výslovně neaktivuje.** Toto pravidlo není souhlasem s
odesláním ani náhradou recipient-specific právního oprávnění.

## 4. Přehled technických schopností a hranice tvrzení

| Oblast | Co současná codebase obsahuje | Co z toho nelze automaticky tvrdit |
|---|---|---|
| Akvizice | Operátorem spouštěný discovery/profiling pipeline, limity nákladů a stav úloh. | Že je konkrétní zdroj dostupný, placený provoz schválený, výsledky přesné nebo kontaktování povolené. |
| Kontakty a personalizace | Enrichment, kvalifikace a generování návrhů z dostupných dat. | Že je každá nalezená osoba rozhodovatel, že je správný kontakt nebo že modelový text je pravdivý. |
| Inbox a e-mail | Adaptéry Gmail, Microsoft 365 a SMTP/IMAP; zprávy se ukládají do existujícího lokálního úložiště. | Že konkrétní mailbox funguje, zpráva dorazila, thread je správně spárován nebo transport byl živě ověřen. Historický connection-only test není end-to-end test. |
| Odeslání | Outbox, lidské schválení, suppression/opt-out, recipient a send gates, limity, deduplikace a pause/kill-switch kontroly. Přísný český reviewed-sending path používá single-use SMTP/IMAP permit. | Že je produkční odesílání právě aktivní, právně povolené nebo bezpečně ověřené v živém prostředí. Schválení návrhu samo o sobě nestačí. |
| AI | Konfigurovatelný Claude/Codex provider; taskově izolované volání, rozpočtová kontrola a review workflow. | Že byl model v tomto tasku spuštěn, že jsou live přihlašovací údaje funkční nebo že odpověď bez schválené znalosti může být odeslána. |
| Knowledge | Jediným povoleným zdrojem stagingu výňatků je `skills/communication_knowledge.local.md`. Import zaznamenává původ, rozsah a hash; stage/save nastavuje `pending` / `unverified`; zákaznické odpovědi a konverzační preview používají jen relevantní, aktuální, ověřené a člověkem schválené DB položky. `Brain.load_skill()` fail-closed odmítá `product_knowledge.md` a `competitive_intel.md`. | Že samotná existence či načtení souboru schvaluje tvrzení, že import něco schvaluje automaticky, nebo že je stav znalostí v produkční databázi ověřen. Bez relevantní schválené znalosti se odpověď nevygeneruje a zůstává člověku. |
| Handoff | Klasifikace obchodních důvodů, shrnutí kontextu a operátorské fronty. | Že existuje skutečně přidělený člověk, oznámení, SLA nebo že zákazníka již někdo kontaktoval. |
| Telefonie recepce.tech | Historické obchodní kandidáty popisovaly možné telefonické scénáře a integrace. | Že tato zákaznická telefonní funkce je implementována v R FLOW nebo nasazena u klienta. |

Technické podrobnosti a každodenní provoz popisuje
[How R Flow works](./how-it-works.md), [Approval and sending](./approval-and-sending.md),
[Czech outreach](./czech-outreach.md) a
[Pilot operations runbook](./PILOT_OPERATIONS_RUNBOOK.md).

## 5. Aktuální architektura R FLOW

Architektonický snapshot vychází z repozitáře k 17. 11. 2026; pozdější
runtime knowledge gate je popsána podle aktuálního kódu. Žádný z těchto údajů
nepotvrzuje produkční nasazení ani živou dostupnost služeb.

- **Aplikace:** Python package zachovává historický název `sellbird`; R FLOW
  je operátorská aplikace nad stejným backendem, lokálním dashboardem a
  existující SQLite databází. Desktopová aplikace je obal dashboardu, nikoli
  paralelní backend.
- **Dashboard/API:** FastAPI obsluhuje lokální operátorské rozhraní. HTML/CSS/JS
  jsou soubory v repozitáři bez samostatného frontend build kroku.
- **Databáze:** `StateManager` používá existující SQLite a verzované
  `PRAGMA user_version` migrace v [state.py](../sellbird/state.py).
  Migrace se při inicializaci mohou spustit automaticky; otevření zapisující
  části proto není read-only kontrola.
- **Akvizice:** [acquisition_engine.py](../sellbird/acquisition_engine.py)
  provádí explicitně vyžádané discovery, profilování, contact-finding,
  ověření a přípravu draftů. Stav úloh je uložen v existující DB; nevytváří
  druhou databázi.
- **Konverzace a řízení operátora:** [operator_center.py](../sellbird/operator_center.py)
  spravuje oprávnění, režimy odpovědí, pause a operátorské přezkoumání.
  [sales_handoff.py](../sellbird/sales_handoff.py) klasifikuje důvody a
  vytváří kontextový handoff.
- **AI a rozpočet:** modelové úlohy jsou oddělené od nástrojových oprávnění.
  [ai_cost_control.py](../sellbird/ai_cost_control.py) a Brain/provider
  implementace řídí rozpočtové rezervace a volání.
- **Knowledge:** [knowledge_ingest.py](../sellbird/knowledge_ingest.py)
  omezuje import na allowlist, zaznamenává původ a hash souboru a při výběru
  odmítá zastaralé, neověřené či neschválené DB položky. [Brain](../sellbird/brain.py)
  fail-closed blokuje přímé načtení `product_knowledge.md` a
  `competitive_intel.md`. Handler a konverzační preview bez relevantní
  schválené znalosti nevytvoří odpověď; konverzace se předá člověku.
- **Odesílání:** Outbox a deterministické kontroly oddělují návrh, obsahové
  review, autorizaci příjemce, Outbox approval a transport. Pause All,
  sending pause, suppression a omezení duplicit jsou samostatné pojistky.
- **Runtime:** podporovaný model je spuštění dashboardu a operátorem vyvolané
  úkony. Historické heartbeat/daily-workflow postupy nejsou podporovanou
  službou. Neinstalovat ani nespouštět starý scheduler.

## 6. Bezpečnostní a provozní invarianty

Tyto principy platí nezávisle na tom, zda je daná obchodní znalost schválena:

1. **Žádný automatický outbound z pouhé přípravy.** Výzkum, draft, analýza,
   schválení obsahu a odeslání jsou odlišná oprávnění. Zachovat ruční approval
   a výslovnou aktivaci; autopilot, bulk send ani kampaně se tímto dokumentem
   nepovolují.
2. **Autorizace není deliverability.** Veřejná nebo odhadnutá adresa ani
   ověření e-mailu nedokládají souhlas. Před odesláním vyžadovat platnou,
   adresně specifickou autorizaci a právní/transparentní evidenci podle
   aktivního přísného workflow. Nejde o právní radu.
3. **Fail closed.** Chyba databáze, AI, provideru, oprávnění, rozpočtu, stavu
   Outboxu nebo nejednoznačný výsledek nesmí vést k odeslání, opakování,
   schválení ani úspěchem vypadajícím fallbacku.
4. **Příchozí zpráva zastavuje pokračování.** Deduplikovat zprávy; respektovat
   opt-out, suppression, bounce a stop-on-reply. Nejasný thread ponechat
   člověku.
5. **Lidské schválení znalostí.** Import nikdy nic neschvaluje. Změna
   zdrojového souboru zneplatní staré výňatky podle hashe. Neschválené,
   neověřené nebo zastaralé tvrzení se nesmí dostat do zákaznické odpovědi.
   `product_knowledge.md` a `competitive_intel.md` se do agentních promptů
   nenačítají; Handler a konverzační preview používají jen relevantní,
   aktuální, ověřené a schválené DB položky. Bez nich se draft nevytvoří a
   případ zůstává člověku. Produkční obsah DB nebyl tímto ověřením kontrolován.
6. **Lidské předání zachovává kontext.** Zahrnout jen doložené informace,
   neznámé označit, nepřikládat cizí konverzaci a neslibovat čas odpovědi.
7. **Budget a stop controls jsou trvalé.** Nákladové limity, atomické
   rezervace, Pause All a send kill switch se nesmějí resetovat při restartu
   ani obcházet přes jiný příkaz, účet nebo kanál.
8. **DB je chráněná provozní evidence.** Před jakoukoli produkční migrací
   vyžadovat schválený backup, rehearsál a obnovovací postup. Neprovádět
   produkční migraci mimo řízené údržbové okno.
9. **Žádné tajné či osobní údaje ve veřejných artefaktech.** Veřejné docs,
   testy a reporty nesmějí obsahovat reálná jména, kontakty nebo podniky
   nalezené při testování ani obsah zákaznické DB.

## 7. Hierarchie zdrojů pravdy a řešení rozporů

Tento návrh se stává centrálním schváleným souhrnem až po lidském schválení.
Po schválení stále nenahrazuje runtime důkazy ani příslušné detailní zdroje.

Při určování konkrétní otázky používat v tomto pořadí:

1. **Bezpečnost, zákon a výslovné oprávnění.** Přísnější omezení, aktuální
   právní požadavky a zákaznické opt-outy mají přednost. Neznámý stav znamená
   zastavit a předat člověku.
2. **Skutečný efektivní provozní stav.** Živá instance, aktivní DB, účinná
   konfigurace, provider evidence a oprávnění určují, co právě běží. Nikdy
   nevyvozovat jejich stav pouze z tracked výchozího YAML nebo z tohoto
   dokumentu.
3. **Současný kód a reprodukovatelné testy.** Určují, co je implementováno v
   repozitáři; testy s mocky dokazují jen simulované chování, nikoli živou
   dostupnost nebo produkční připravenost.
4. **Lidsky ověřené a schválené obchodní tvrzení s dohledatelným důkazem.**
   Používat jen pro přesně vymezený rozsah. Schválený výňatek nemůže rozšířit
   skutečnou technickou funkčnost ani udělit oprávnění k odeslání.
5. **Aktuální provozní a projektová dokumentace.** Použít ji jako postup a
   souhrn, pokud odpovídá kódu/configu a má datum nebo verzi.
6. **Tento centrální dokument.** Je indexem a shrnutím; po schválení
   sjednocuje terminologii, nikoli runtime chování.
7. **Knowledge candidates, návrhy, roadmapa, historické reporty a přílohy.**
   Dokud nejsou výslovně ověřené a schválené, slouží pouze k review a nesmí
   být použity jako customer-facing facts.

Pokud se zdroje rozcházejí:

- nejprve určit, zda jde o rozpor mezi skutečným provozem, kódem, obchodním
  tvrzením nebo historickou zprávou;
- použít nejnovější ověřený důkaz daného typu, nikoli automaticky nejnovější
  datum souboru;
- nikdy nezměnit pending claim na fakt jen proto, že jej jiný kandidát
  opakuje;
- nepřepsat existující migraci, DB, konfiguraci nebo bezpečnostní gate kvůli
  dokumentačnímu rozporu;
- zaznamenat nejasnost, držet činnost v bezpečnějším stavu a požádat
  oprávněného člověka o rozhodnutí. Po schválení aktualizovat centrální i
  dotčený detailní zdroj a znovu ověřit ingest/hash.

## 8. Deset původních detailních knowledge candidates

Každá položka níže popisuje původní kandidátní specifikaci, nikoli schválený
podklad pro generování zákaznických odpovědí. Původní soubory byly odstraněny;
tento přehled zachovává jejich témata a dřívější schvalovací hranice.

1. **company_overview.md** —
   poskytovatel, R FLOW/product distinction, identity and organization claims.
2. **product_virtual_reception.md** —
   produktový rozsah, podmíněné funkce, kvalifikace a FAQ.
3. **pricing_and_custom_quotes.md** —
   oba modely spolupráce, ceny, kredit a individuální nabídky.
4. **sales_arguments.md** —
   argumentace, potřeby a hranice obchodních přínosů.
5. **objection_handling.md** —
   námitky, odpovědi, eskalační hranice.
6. **communication_style.md** —
   jazyk, vykání, tón, follow-up návrh a komunikační pravidla.
7. **sales_handoff_rules.md** —
   povinné předání, obsah shrnutí a provozní potvrzení.
8. **telephony_sim_integration.md** —
   telefonní číslo/SIM; neověřený technický kandidát mimo e-mailový pilot.
9. **case_study_anonymized_wellness.md** —
   anonymizovaný případ; není referencí bez ověření a souhlasu.
10. **development_roadmap.md** —
    plánované směry, ne hotové ani termínované funkce.

Původní importní allowlist obsahoval deset detailních kandidátů; nyní je
importer omezen na zachovaný soubor
[`skills/communication_knowledge.local.md`](../skills/communication_knowledge.local.md).
Historická struktura kandidátů nebyla sloučena ani změněna tímto dokumentem.
Checklist, tvrzení vyžadující ověření a bezpečnostní garance importu jsou v
[KNOWLEDGE_APPROVAL_CHECKLIST.md](./KNOWLEDGE_APPROVAL_CHECKLIST.md).

## 9. Roadmapa recepce.tech — pouze plánované směry

Žádná z položek níže není tímto dokumentem označena jako aktuálně dostupná
nebo právě vyvíjená. Proveditelnost, rozsah i priorita se musí individuálně
ověřit; není stanoven garantovaný termín dodání.

1. **Stabilizace a produkční provoz:** stabilita recepcí a spojení, monitoring
   a diagnostika hovorů, hodnocení konverzací, bezpečné lidské předání.
2. **Integrace:** kalendáře, rezervace, CRM, interní systémy a následné úkoly.
3. **Pokročilejší automatizace:** schopnosti recepcí, zpracování požadavků,
   kontext a návaznost, přehledy a analytika hovorů.
4. **Individuální řešení a škálování:** řešení na míru, vlastní workflow,
   pokročilé integrace a další obory.

Statusové hranice jsou uvedeny v tomto oddílu; původní
`development_roadmap.md` byl odstraněn.
Konkrétní poptávku po plánované či vlastní funkci předat člověku; roadmapu
neprezentovat jako příslib.

## 10. Poslední ověřený stav projektu

Read-only kontrola místní databáze a účinné konfigurace proběhla
**2026-11-17**; žádný obsah zpráv ani přihlašovací údaje nebyly zahrnuty do
reportu. Nejde o ověření vzdálené nebo jiné produkční instance.

- Místní SQLite `data/sellbird.db` byla otevřena pouze přes `mode=ro`:
  `user_version=27`, `integrity_check=ok`. Kód obsahuje migrace až po v29.
  V tomto tasku migrace neproběhla; rehearsal na dočasné kopii je ověřena
  samostatně v aktivačním reportu. Viz
  [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md).
- Runtime znalosti nebyly v cleanup změněny a žádné nové tvrzení nebylo
  automaticky stageováno ani schváleno. Původních deset zdrojových souborů je
  odstraněno; tento historický snapshot nedokládá současný obsah DB na cílovém
  hostu. Importer nyní povoluje pouze zachovaný
  `skills/communication_knowledge.local.md`.
- Lokální operátorský stav byl read-only ověřen: `reply_mode=manual_review`,
  Pause All i send kill switch jsou neaktivní, automatické zpracování i
  automatické odpovědi jsou vypnuté. AI budget je `disabled`; neproběhlo žádné
  placené AI volání. Neaktivní Pause All není náhradou za vypnutý e-mail.
- SMTP/IMAP připojení ani autentizace nebyly v tomto tasku navázány, protože
  by předaly přihlašovací údaje externímu provideru. Žádná zpráva odeslána
  nebyla; živý Inbox→Outbox round-trip zůstává neověřený.
- Poslední readiness report uzavírá **NOT READY**: zbývají databázová záloha
  a řízená migrace, lidské schválení potřebných znalostí, živý provozní test,
  ověřené právní/sender evidence a určený handoff owner.
- Bezpečná celá sada spuštěná v tomto tasku:
  `.venv/bin/pytest -q -m 'not real_claude_cli'` —
  **4 393 passed, 23 skipped, 3 deselected, 0 failed**, 18 787 varování,
  273,30 s. Testy označené `real_claude_cli` byly záměrně vyloučeny.
  Mockované testy nedokládají živé AI, e-mail ani nasazení; podrobnosti a
  cílené regresní testy jsou v
  [PRODUCTION_ACTIVATION_REPORT.md](./PRODUCTION_ACTIVATION_REPORT.md).
- Pracovní strom již před tímto taskem obsahoval rozsáhlé necommitnuté změny.
  Nebyly vráceny ani přepsány. Tato změna přidává pouze tento dokument.

**Konfigurace lokálně ověřena, produkční konfigurace nikoli:** loader vybral
lokální override `sellbird.local.yaml`. Z načtených efektivních nastavení
byly zaznamenány pouze bezpečné přepínače: e-mail `disabled`, provider
`smtp`, `require_approval=true`, follow-upy a denní workflow vypnuté, český
compliance guard zapnutý, `reviewed_sending` vypnutý a brain provider
`claude`. Tracked [sellbird.yaml](../sellbird.yaml) uvádí
`channels.email.enabled: true`; lokální override jej vypíná. Tajné hodnoty
nebyly vypsány. To neověřuje konfiguraci vzdálené produkční instance a
produkční konfigurace nebyla změněna.

## 11. Rozhodnutí nutná před zákaznickým použitím

- Přidělit neveřejně odpovědného vlastníka znalostí, lidských handoffů a
  provozních incidentů.
- Ověřit a schválit identitu dodavatele a jednotlivá produktová tvrzení.
- Potvrdit, které formy spolupráce jsou skutečně nabízené a jaké jsou jejich
  podmínky; bez toho ceny a kreditové otázky vždy eskalovat.
- Jednotlivě schválit pouze potřebné výňatky a ověřit jejich aktuální zdroj.
- Stanovit oprávnění příjemců, mailbox, kontrolní postup a incidentní
  odpovědnost; provést pouze výslovně schválené testy.
- Vytvořit a ověřit zálohu, schválit údržbové okno a bezpečně nasadit migraci
  až po rehearsal a kontrole obnovy.
- Vyřešit rozdíl mezi checked-in a efektivní e-mailovou konfigurací.
- Teprve po aktualizovaném readiness review posuzovat pilot. Tento dokument
  pilot nepovoluje; současný závěr zůstává **NOT READY podle posledních
  zaznamenaných důkazů**.
