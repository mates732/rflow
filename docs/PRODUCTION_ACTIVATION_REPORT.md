# R FLOW — report připravenosti k produkční aktivaci

Datum ověření: **2026-11-17**

## Verdikt: NOT READY

Bezpečně ověřený lokální stav ještě neopravňuje ke spuštění zákaznického
pilotního provozu. Kritické lidské a externí brány zůstávají otevřené:
schválení znalostí, produkční záloha a migrace, potvrzení cílové konfigurace,
ověření vlastní testovací schránky a určení provozního vlastníka.

Nebyla provedena produkční migrace ani změna produkční konfigurace. Nebyl
kontaktován e-mailový provider, odeslán e-mail ani provedeno živé/placené AI
volání. Autopilot, automatické schvalování znalostí a outbound kampaň nebyly
aktivovány. Kontrola místní SQLite a konfigurace byla pouze read-only.

Použité štítky:

- **DONE** — práce nebo dokumentace je dokončena.
- **VERIFIED** — výsledek má konkrétní test nebo read-only důkaz.
- **BLOCKED** — čeká na externí přístup nebo rozhodnutí člověka.
- **NOT DONE** — nebylo provedeno; neprezentuje se jako hotové.

## 1. Co bylo změněno

| Stav | Změna a důkaz |
|---|---|
| **DONE / VERIFIED** | Opraven fail-closed bug v `operator_center`: pokud AI označí odpověď jako `unknown`, výstup i auditní pokus nyní obsahují prázdný zákaznický draft. Zpráva se předá do `needs_attention`; regresní test ověřuje i případ, kdy model současně vygeneruje nepodložený text. |
| **DONE / VERIFIED** | Rozšířen izolovaný sales E2E tok: nový prospekt a příchozí zpráva, schválená znalost, nezávislá kontrola draftu, Outbox review, operátorské schválení přes API, odeslání pouze falešným providerem, následná zpráva zákazníka a předání kreditových podmínek člověku bez vytvoření další odpovědi. |
| **DONE / VERIFIED** | Přidán test selhání pozdější migrace v29: dokládá rollback celé transakce na původní v27, bez částečného v28 schématu, a úspěšné opakování po odstranění syntetické chyby. |
| **DONE** | Opraveny readiness/runbook dokumenty, aby netvrdily neověřenou SMTP/IMAP autentizaci, neuváděly lokální databázové počty a rozlišovaly lokální stav od vzdálené produkce. Starší readiness report je výslovně označen jako historický. |
| **DONE** | Deset dříve připravených knowledge candidates bylo následně odstraněno na výslovný pokyn provozovatele. Zachované soubory v `skills/` zůstávají beze změny; žádná znalost nebyla automaticky schválena. |

Oprava neaktivuje AI, e-mail, obchodní znalosti ani automatizaci. Zachovány
zůstaly existující necommitnuté změny; nebyl proveden reset, checkout, clean,
commit ani push.

## 2. Databáze a migrace

| Stav | Zjištění |
|---|---|
| **VERIFIED** | Jediná dostupná databáze [data/sellbird.db](../data/sellbird.db) byla otevřena read-only. `PRAGMA user_version=27`, `PRAGMA integrity_check='ok'`. Nebyla zjištěna ani ověřena samostatná vzdálená produkční DB. |
| **VERIFIED** | Kód obsahuje schéma/migrace do v29. Na jednorázové kopii vytvořené přes SQLite online backup API proběhl přechod v27→v29. Integrita byla `ok`, existující tabulky zachovaly počty a hodnoty ve společných sloupcích a všech devět v28 provenance/review polí bylo přítomno. |
| **VERIFIED** | Druhé `StateManager.init_db()` nad rehearsal kopií bylo idempotentní. Po zkoušce byla kopie i případné SQLite sidecary odstraněny; aktivní DB zůstala v27 a její kontrolní snapshot se nezměnil. |
| **VERIFIED** | Izolované testy vynucují chybu během v28 i později ve v29. Upgrade používá jednu transakci; při chybě zůstala původní verze a v28 změny byly vráceny. Samostatný backup test pokrývá obnovu pracovní kopie ze snapshotu. |
| **BLOCKED** | Produkční migrace nebyla provedena. Před ní je nutné určit údržbové okno, vytvořit zálohu na výslovně schválené zabezpečené cestě, ověřit obnovu a provést rehearsal z této konkrétní zálohy. |

Migrace v28 přidává zdroj, cestu/sekci, hash, čas ingestu a review metadata.
Legacy znalost bez `source_ref`, která byla schválena, se při migraci bezpečně
vrací do `pending`; migrace nic neschvaluje. Migrace v29 vytváří historickou
tabulku, na kterou aktuální e-mailový workflow není napojen. Neexistuje
down-migrace: návrat znamená zastavit všechny procesy a obnovit ověřenou
zálohu. Idempotentní doplnění tokenových sloupců v AI rezervacích probíhá po
hlavní migrační transakci a při dalším startu se znovu kontroluje.

Přesný budoucí postup je v [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md).
Dokud není záloha a údržbové okno schválené, nespouštět na cílové DB první
`sellbird dashboard`: inicializace může migraci spustit.

## 3. Efektivní lokální konfigurace a integrace

| Stav | Zjištění |
|---|---|
| **VERIFIED — pouze lokální** | Efektivní loader vybral `sellbird.local.yaml`. Bez zobrazení tajných hodnot: provider `smtp`, e-mail `disabled`, `require_approval=true`, follow-upy i denní workflow vypnuté, český compliance guard zapnutý, `reviewed_sending` vypnutý a brain provider `claude`. Tracked [sellbird.yaml](../sellbird.yaml) má výchozí `channels.email.enabled: true`; místní override jej vypíná. |
| **VERIFIED — pouze lokální** | Runtime control flags: `reply_mode=manual_review`, Pause All neaktivní, send kill switch neaktivní, automatické zpracování i automatické odpovědi vypnuté. AI budget je `disabled`. Hlavní e-mailová ochrana lokální instalace je `enabled=false`; neaktivní Pause All samo o sobě není ochranný režim. |
| **BLOCKED** | Efektivní konfigurace vzdálené produkční instance nebyla dostupná. Lokální override ani tracked výchozí soubor nedokládají její stav. Před pilotem ověřit konfiguraci na cílovém hostu bez výpisu secretů. |
| **NOT DONE** | SMTP/IMAP připojení, autentizace, odeslání, příjem, thread matching, retry a provider round-trip nebyly živě testovány. Provider nebyl kontaktován; nebyl použit skutečný mailbox. |
| **NOT DONE** | Nebylo provedeno živé Claude/Codex volání ani ověření externí dostupnosti či aktuální ceny modelu. |

## 4. Knowledge a obchodní pravidla

**Stav: BLOCKED — zachované obchodní znalosti vyžadují lidské ověření.** Všech
deset původních souborů z `docs/knowledge_candidates/` bylo odstraněno na
výslovný pokyn a importer je již nemůže načíst. Cleanup nezměnil runtime
znalosti; aktuální obsah cílové/produkční DB ale nebyl ověřen a nelze tvrdit,
že v ní nejsou starší výňatky. Povolený zdroj pro nové staging výňatků je
výhradně `skills/communication_knowledge.local.md`; běžný import vytváří
výhradně `pending` / `unverified` položky a vyžaduje individuální lidské
schválení. Změna zdrojového souboru zneplatní zastaralé výňatky.

K lidskému potvrzení patří:

1. Identita dodavatele a přesné veřejné obchodní údaje.
2. Zda jsou skutečně nabízeny oba modely spolupráce — průběžná spolupráce i
   předplacený kredit.
3. Všechny ceny, sazby, minimální kredit, expirace, pravidla čerpání, vratky,
   dobíjení, fakturace a platební podmínky. Žádné částky ani podmínky nejsou
   v tomto reportu stanoveny.
4. Které funkce virtuálního asistenta jsou dnes skutečně implementované a
   dostupné; možnost platformy, individuální vývoj ani plán nejsou důkazem
   nasazené funkce.
5. Demo, technická integrace/SIM, případová studie a oprávnění k jejímu
   zveřejnění, roadmapa a status každé plánované funkce.
6. Konkrétní osoba/kanál pro lidské předání, odpovědnost, reakční doba a
   zastupitelnost — toto patří do privátní provozní konfigurace, ne do
   veřejné dokumentace.
7. E-mailová právní/sender evidence a oprávnění kontaktovat konkrétní
   příjemce.

Neznámá nebo nedoložená odpověď vždy vyžaduje člověka. Kód nyní odmítá i
modelový text draftu při kategorii `unknown`. Cenové nabídky, slevy, demo,
SIM/technická kompatibilita, refund/credit podmínky, individuální podmínky,
závažná námitka a výslovný požadavek na člověka se předávají člověku.
Follow-up smí být nejvýše jeden po čtyřech českých pracovních dnech od
skutečného odeslání a nikdy po odpovědi/odmítnutí/suppression; lokální
automatické follow-upy jsou vypnuté.

Kontrolní přehled všech tvrzení je v
[KNOWLEDGE_APPROVAL_CHECKLIST.md](./KNOWLEDGE_APPROVAL_CHECKLIST.md).

## 5. Workflow, bezpečnost a monitoring

| Oblast | Stav / důkaz | Omezení |
|---|---|---|
| Prospekt → Inbox → klasifikace → schválená znalost → generování/review → Outbox | **VERIFIED** v izolovaném E2E testu `test_sales_flow_e2e_draft_only_handoff_and_context`. | Test používá SQLite fixture a falešného providera; není to zákaznický provoz. |
| Operátorské schválení a fake send | **VERIFIED**: test schvaluje konkrétní Outbox item přes dashboard API a posílá pouze fake providerem. | Žádná skutečná zpráva se neposlala. |
| Nová odpověď zákazníka, kontext a lidské předání | **VERIFIED**: E2E test synchronizuje další zprávu, zachová konverzaci a předá neznámé kreditové podmínky; další zákaznický draft zůstane prázdný. | Skutečná mailbox synchronizace nebyla ověřena. |
| Obchodní scénáře | **VERIFIED** v oddělených testech: obecný zájem, cena, průběžný/kreditový model, podmínky kreditu/vrácení, demo, SIM, námitky, opakované odmítnutí a požadavek na člověka. | Edge scénáře jsou rozdělené mezi E2E, handoff a unit/integration testy, ne všechny v jediném testu. |
| Duplicitní inbound a zrušení starého draftu | **VERIFIED** v E2E a `test_outbox_native.py`; druhá kopie nezaloží další handoff a nová zákaznická zpráva ruší zastaralý pending draft. | Nejde o živý provider test. |
| AI/provider failure | **VERIFIED** izolovaně: AI chyba nevytvoří odpověď; falešná chyba odeslání je zaznamenána a není automaticky považována za úspěch. | Živé selhání externí služby nebylo simulováno proti reálné schránce. |
| Human approval, send permissions, stop-on-reply, suppression/unsubscribe, deduplikace, Pause All a kill switch | **VERIFIED** regresními testy v operator/outbox/review/security sadách. | Praktické ověření na nasazeném hostu nebylo provedeno. |
| Cost-control | **VERIFIED** testy: placené AI je defaultně blokované bez aktivního budgetu/ceníku; rezervace, limity, retry a restart jsou testované. | Aktuální AI budget je lokálně disabled; žádné živé/placené volání. |
| Dashboard / Operator Center | **DONE**: existují přehledy `/api/today`, `/api/system/status`, `/api/operator/status`, Inbox, Outbox, Conversations, Usage a Activity. | Nebyl proveden browserový průchod proti cílové instalaci. Activity vrací omezené poslední záznamy; externí alerting/SLA zde není. |
| Provozní monitoring | **BLOCKED** pro pilotní odpovědnost: určený lidský operátor, notifikace, reakční doba a eskalační fallback nejsou potvrzeny. | Dashboard není náhrada alertingu ani dostupné lidské obsluhy. |
| DB outage / obnova na hostu | **NOT DONE** jako provozní test. Transakční rollback a backup/restore jsou ověřené na izolovaných kopiích. | Před pilotem je nutné potvrdit obnovu z konkrétní schválené zálohy. |

## 6. Testy a skutečné výsledky

| Stav | Příkaz / test | Výsledek |
|---|---|---|
| **VERIFIED** | `.venv/bin/pytest -q -m 'not real_claude_cli'` | **4 393 passed, 23 skipped, 3 deselected, 0 failed**, 18 787 warnings, 273,30 s. Tři live-CLI testy byly záměrně vyloučeny. Varování jsou převážně deprecation warnings. |
| **VERIFIED** | `.venv/bin/pytest -q tests/test_sales_workflow_e2e.py tests/test_state.py` | **18 passed**, 163 warnings, 2,18 s. |
| **VERIFIED** | `.venv/bin/pytest -q tests/test_state.py tests/test_operator_center.py -k 'knowledge_migration or later_migration_failure or unknown_answer_with_relevant_entry or escalates_without_relevant_approved_knowledge'` | **4 passed, 24 deselected**, 37 warnings, 0,53 s. |
| **VERIFIED** | `.venv/bin/pytest -q tests/test_sales_handoff.py -k mandatory_business_requests_route_to_a_human` | **43 passed, 16 deselected**, including an explicit unused-credit refund request, 1 warning, 0,41 s. |
| **VERIFIED** | `migration rehearsal` na dočasné kopii | v27→v29, integrita `ok`, společná data zachována, provenance sloupce přítomné, druhá inicializace beze změny; aktivní DB beze změny. |
| **VERIFIED** | `.venv/bin/python -m compileall -q sellbird tests` | Úspěch. |
| **VERIFIED** | `node --check sellbird/web/app.js` | Úspěch. |
| **VERIFIED** | `git diff --check` | Úspěch; přidávané necommitnuté soubory byly kontrolovány zvlášť. |
| **NOT DONE** | SMTP/IMAP live connection, vlastní mailbox round-trip, živý model a browserová kontrola cílové instance | Záměrně neprovedeno bez výslovného souhlasu a bezpečného cílového mailboxu. |

Testy v celém bezpečném běhu používají izolované SQLite fixtures a fake/mock
externí služby. Čísla testů nejsou důkazem doručitelnosti, právního souladu,
živých credentials ani produkční dostupnosti.

### Dodatečné ověření po rozšíření evidence a Outboxu

| Kontrola | Příkaz | Výsledek |
|---|---|---|
| Kompletní projektová sada | `.venv/bin/python -m pytest -q --tb=short` | **4 551 passed, 27 skipped, 0 failed**, 19 626 warnings, 363,04 s. |
| PostgreSQL v30→v32 rehearsal | `RUN_ISOLATED_POSTGRES=1 .venv/bin/python -m pytest -q tests/test_postgres_integration.py` | **1 passed**. Dočasný lokální cluster použil pouze syntetická data; Supabase nebylo kontaktováno. |
| Ruff, celý repozitář | `.venv/bin/ruff check --output-format concise` | **Neprošlo:** 1 880 nálezů, z toho 897 automaticky opravitelných. Nezávislé nálezy nebyly hromadně autofixovány; před stavem READY je nutné je roztřídit. |
| Evidence modul a jeho testy | `.venv/bin/ruff check sellbird/evidence.py tests/test_evidence_grounding.py` | Prošlo. |
| Compile, dashboard syntax a whitespace | `.venv/bin/python -m compileall -q sellbird tests`; `node --check sellbird/web/app.js`; `git diff --check` | Všechny tři příkazy skončily úspěšně. |
| Izolace testovacích konfigurací | `tests/conftest.py` a běh celé sady | Testy odmítají načítat checkoutový `.env`, čistí klíčové provozní proměnné a směrují konfiguraci/SQLite do izolovaných fixtures. |

Tento doplněk nemění verdikt **NOT READY**. Ruff zůstává neprošel a nedošlo k
nasazení kontejneru na cílový droplet, živému připojení k Supabase ani SMTP/IMAP
round-tripu.

## 7. Monitoring a pilotní režim

Stávající minimální operátorský přehled pokrývá nové a čekající položky,
Inbox/Outbox stavy, handoffy, aktivitu a AI usage přes dashboard. Pro jeden
pilot použít denní lidskou kontrolu a kontrolu před/po každé synchronizaci;
určit odpovědného operátora a fallback. Externí alerting, SLA a auditní
retence nejsou tímto ověřením potvrzeny.

Budoucí bezpečný pilot smí začít až po uzavření všech kritických bran:

- jeden zákazník a pouze předem povolené kontakty; počet kontaktů a časové
  okno stanoví a schválí člověk;
- každá zpráva čeká v Outboxu na individuální schválení;
- žádné unattended rozesílání, hromadná kampaň ani autopilot;
- ruční Inbox sync a kontrola všech konverzací/handoffů;
- okamžité pozastavení při chybném tvrzení, duplicitě, unsubscribe selhání,
  výpadku, nejistém send statusu, poškození DB či ztraceném handoffu;
- po zastavení nejdřív zachovat DB/logy, zjistit příčinu, ověřit čekající
  Outbox a teprve po lidském schválení obnovit.

Podrobný postup stop/recovery je v
[PILOT_OPERATIONS_RUNBOOK.md](./PILOT_OPERATIONS_RUNBOOK.md). Tento report pilot
neaktivuje.

## 8. Přesné kroky před případnou aktivací

1. Oprávněný člověk zkontroluje centrální zdroj pravdy i každý potřebný
   výňatek, doloží jeho původ a jednotlivě schválí pouze pravdivé aktuální
   položky. Kandidát se nikdy neschvaluje hromadně.
2. Soukromě určit obchodního/technického vlastníka, příjemce handoffu,
   notifikační kanál a reakční dobu. Potvrdit produktové výroky, cenovou
   politiku, kreditové a refund podmínky, demo, SIM/integrace, případovou
   studii a roadmapu.
3. Na cílovém hostu určit skutečnou DB a účinnou konfiguraci bez výpisu
   secretů. Zastavit všechny zapisující procesy; před prvním dashboard startem
   vytvořit novou zabezpečenou zálohu, ověřit integritu a obnovu na oddělené
   kopii. Následně zopakovat rehearsal z této konkrétní zálohy.
4. Získat výslovné schválení údržbového okna a migrace. Spustit pouze
   podporovaný proces podle deployment plánu; ověřit v29, integritu a
   bezpečné `pending` legacy znalosti. Při jakékoli chybě zastavit a obnovit
   pouze ověřenou zálohu.
5. Před povolením e-mailu potvrdit cílový SMTP/IMAP účet, sender identity,
   SPF/DKIM/DMARC, unsubscribe/suppression, právní/recipient evidence a
   explicitní oprávnění k testu. Potom provést pouze inbound/testovací tok
   do vlastní schránky. Jakýkoli skutečný outbound vyžaduje další výslovné
   schválení konkrétní zprávy.
6. Zachovat `require_approval=true`, automatické zpracování/odpovědi a
   follow-up automatizaci vypnuté. Neaktivovat AI budget bez schváleného
   limitu/ceníku a explicitního povolení.
7. Prakticky ověřit Pause All, send kill switch, restart, Outbox approval,
   stop-on-reply a handoff na cílovém hostu. Pro první pilot stanovit jeden
   zákaznický rozsah a lidské limity; po každé zprávě zkontrolovat výsledek.
8. Před prvním zákaznickým použitím vytvořit nový readiness záznam s důkazy.
   Verdikt může být změněn pouze po uzavření všech CRITICAL bran.

Do té doby zůstává jednoznačný verdikt **NOT READY**.
