# R FLOW — závěrečný audit před pilotem

## Verdikt: NOT READY

Audit hodnotí zdrojový kód, izolované testy, dostupný lokální stav a historicky
zaznamenané e-mailové kontroly. Při dřívějším běhu byla ověřena SMTP
autentizace u Zoho, IMAP autentizace po zapnutí IMAP, synchronizace 4 zpráv,
jejich uložení do SQLite a Inbox API. Tyto výsledky se zde znovu neoznačují za
neověřené. Neprokazují však odeslání zprávy, její doručení, přijetí řízené
odpovědi, její přiřazení ke konverzaci ani kompletní živé zpracování.
V tomto pokračování nebyla provedena žádná autentizace ani odeslání. Produkční
host/DB a právní oprávnění kontaktovat konkrétní příjemce zůstávají mimo
ověřený rozsah. Source of Truth je uživatelem výslovně schválen; další znalosti
schváleny nebyly.

R FLOW je interní akviziční a počáteční e-mailový komunikační systém pro
zákaznický produkt, kterým jsou virtuální asistenti. R FLOW není telefonní
platforma a neobsahuje SIP/GSM infrastrukturu. Produktové možnosti uvedené v
obchodních znalostech nejsou tímto auditem ověřeny jako nasazené funkce
zákaznického produktu.

## Stavová legenda

- **DONE** — změna v kódu nebo dokumentaci byla provedena.
- **VERIFIED** — konkrétní test nebo read-only důkaz potvrdil uvedený stav.
- **BLOCKED** — vyžaduje externí přístup, produkční oprávnění nebo lidské
  rozhodnutí.
- **NOT DONE** — nebylo provedeno; nevyvozujte funkčnost z existence modulu.

## Architektura a skutečný stav

| Oblast | Stav | Důkaz a hranice |
|---|---|---|
| Backend a API | **VERIFIED — izolované testy** | Python backend a API jsou v repozitáři; testy používají izolované databáze a TestClient. Živý provoz API ani oprávnění cílového hostu nebyly ověřeny. |
| Dashboard | **VERIFIED — API/regrese; UI částečně ověřeno** | Statický dashboard je v `sellbird/web/`; backendové status, Inbox, Outbox, operator controls a handoff mají testy. API nyní vrací všechny `needs_human` konverzace i tehdy, když jsou starší než posledních 100 ostatních vláken. Kompletní vizuální průchod UI proti produkčním datům ani přístup na cílovém hostu nebyl proveden. |
| Akvizice a kvalifikace | **VERIFIED — simulace** | `acquisition_engine.py` a discovery/profile části mají samostatné testy. Nový E2E volá skutečný `run_discovery()` s fake providerem a `qualify_discovery()`; profilový kontakt je synteticky vložen do dočasné DB, nejde o běh webového profilovacího collectoru. Žádný externí provider nebyl kontaktován a nebyl utracen kredit. Kvalifikace sama nezakládá právní oprávnění k oslovení. |
| Personalizace | **VERIFIED — mockovaný model** | Writer i personalizovaný preview používají jako produktový zdroj pouze připnutý Source of Truth. Produktová konfigurace, nabídka a historické Scout poznámky se do těchto zákaznických promptů neposílají; bez platného zdroje se model nevolá. Preview používá omezené firemní důkazy, vyžaduje citace, odmítá nepodloženou nabídku dema a vrací `draft_review_only`, `sending_enabled=false`. Preview samo nevytváří sendable Outbox položku. Žádné živé AI volání neproběhlo. |
| Databáze | **PASS — lokální rehearsal; cílová DB NOT VERIFIED** | Read-only kontrola lokální `data/sellbird.db` potvrdila `user_version=27`, `integrity_check=ok`, 34 aplikačních tabulek a 35 tabulek včetně SQLite `sqlite_sequence`. Rehearsal v27→v29 na dočasných kopiích prošel: integrity, počty řádků stávajících tabulek, požadované v28/v29 objekty, druhé `init_db()` i obnova kopie v27. Originál zůstal v27; cílová/provozní DB zůstává neznámá. Produkční migrace nebyla provedena. |
| SMTP autentizace | **HISTORICKY OVĚŘENO** | Předchozí test připojil Zoho SMTP přes TLS na portu 465 a autentizace uspěla. V aktuálním běhu nebyla opakována; není důkazem odeslání ani doručení. |
| IMAP autentizace, synchronizace a Inbox API | **HISTORICKY OVĚŘENO** | Po zapnutí IMAP proběhla úspěšná autentizace; synchronizovaly se 4 zprávy, uložily se do SQLite a Inbox API je zobrazilo. Jde o předchozí ověření, nikoli o řízenou odpověď na nově odeslanou testovací zprávu. |
| Skutečné SMTP odeslání, doručení a round-trip odpovědi | **NOT VERIFIED / REQUIRES USER AUTHORIZATION** | Z dostupných důkazů nelze potvrdit, že R FLOW testovací zprávu odeslal, že ji druhá schránka přijala, ani že její odpověď IMAP stáhl a přiřadil. Žádná taková akce nebyla provedena v tomto pokračování. |
| Mail parsing, thread matching a bezpečnostní chování | **PASS — izolované testy** | Fake/testy pokrývají text/HTML, MIME metadata a přílohy, threading, deduplikaci, výpadek providera, stop-on-reply, suppression a handoff. Nejsou důkazem živého připojení ani skutečného round-tripu. |
| Outbox a lidské schválení | **VERIFIED — mock** | E2E generuje preview pro uložený syntetický kontakt, předá ho přes `stage_preview()` do pending review, ověří ruční schválení přes API a fake-provider odeslání. Neověřuje živé send permission, právní oprávnění ani doručení. |
| Inbox, odpovědi a handoff | **PASS — izolované testy; skutečné převzetí NOT VERIFIED** | E2E ukládá odpověď, páruje ji na kontakt/vlákno, uchovává kontext a směruje cenu, schůzku, pozitivní zájem, stížnost, přílohu i chybějící zmíněnou přílohu do `needs_human`; handoff přežije nový `StateManager`/restart. Neznámý výsledek klasifikace se fail-closed předává člověku. Dashboard API zobrazí i staré nevyřešené handoffy. Fake provider neodesílá; upozornění operátorovi, jeho identita ani skutečné převzetí nebyly ověřeny. |
| Follow-up | **VERIFIED — izolovaná logika; aktivace BLOCKED** | Samostatná reviewed cesta počítá nejvýše jeden follow-up po čtyřech českých pracovních dnech a testy zahrnují české svátky. Nová regresní kontrola blokuje reviewed follow-up po ručním zastavení kontaktu, změně stavu na replied/opt-out/bounce/lost/meeting/closed nebo suppression. Akviziční režim jeho staging blokuje; lokální override má `follow_ups=false` a permission `follow_up_automation` je defaultně vypnutá. Cílové nastavení nebylo ověřeno. Legacy vícekrokové sekvence nepoužívat pro pilot. |
| Knowledge | **DONE — Source of Truth uživatelem schválen; další znalosti dál gated** | Přesné znění `docs/SOURCE_OF_TRUTH.md` je explicitně uživatelem schválené; loader jej ověřuje připnutým SHA-256 a relevantní výňatky poskytuje Handleru, Operator Centeru, communication preview, Writeru i personalizovanému preview. V promptu má přednost při rozporu. Obsah a frontmatter dokumentu nebyly změněny; runtime schválení vychází z výslovného rozhodnutí, nikoli ze zastaralých metadat ve frontmatter. `Brain.load_skill()` dál odmítá `product_knowledge.md` i `competitive_intel.md`, včetně cestových názvů; produktová konfigurace a Scout poznámky nejsou důkazem produktových tvrzení pro Writer. Bez platného Source of Truth Writer i preview selžou uzavřeně. Ostatní DB výňatky dál vyžadují existující verifikaci a schválení. Přesná chybějící odpověď vede k lidskému předání. Výhrady a neúplnosti uvedené v samotném Source of Truth zůstávají závazné; ověření cílové DB a schválení jiných tvrzení jsou stále BLOCKED. |
| Cost control a AI | **VERIFIED — izolované testy; live NOT DONE** | Rozpočtové rezervace, limity, selhání a izolace providerů mají regresní testy. Lokální efektivní provider je `claude`; live model, externí cena ani produkční budget nebyly ověřeny. |
| Pause All / kill switch / suppression | **VERIFIED — izolované testy** | Testy pokrývají globální pause, send pause, opt-out/suppression, stop-on-reply, deduplikaci a opakované send-time kontroly. Sender znovu kontroluje oprávnění bezprostředně před provider voláním. Pause All nemůže vzít zpět síťové odeslání, které už provider přijal; stav vzdálené instance je neznámý. |
| Monitoring a restart | **ČÁSTEČNĚ IMPLEMENTOVÁNO — externí dohled NOT VERIFIED** | Dashboard a auditní aktivita poskytují lokální stav backendu, čitelnosti DB, poslední Inbox synchronizace, Pause All a Outboxu. Nekontrolují živé SMTP/IMAP ani AI autentizaci a neposílají externí alerty. `deploy/systemd/sellbird-daily.service` volá vyřazený no-op `sellbird run --daily-only`; jednotku neinstalovat. R FLOW nemá automatický background heartbeat. |
| Právní titul, suppression a soukromí | **NOT VERIFIED — vyžaduje právníka a procesní rozhodnutí** | Technické gate vyžadují evidenci některých podkladů k oslovení a ukládají suppression/opt-out, ale neověřují právní dostatečnost konkrétního kontaktu ani kampaň. Retenční lhůta, automatizovaný proces výmazu/exportu a právní stanovisko nejsou doloženy; viz otázky a primární zdroje níže. |

## Opravy provedené v této etapě

- Odstraněn bypass, kterým Writer i personalizovaný preview dostávaly
  produktový popis, hodnotovou nabídku nebo nabídku z konfigurace místo
  schválených znalostí. Oba nyní používají pouze výňatky z připnuté revize
  Source of Truth a bez této revize model vůbec nevolají.
- Historické Scout `personalization_notes` se již neposílají do Writer promptů
  jako faktický podklad. Tím nemohou doplňovat ani přepisovat schválené
  produktové informace.
- Odstraněn rozpor, kdy personalizované preview vyžadovalo nabídku dema,
  ačkoli dostupnost dema není schváleným faktem. Preview nabídku dema/ukázky
  odmítne.
- Doplněny regresní testy s jedinečnými canary hodnotami v konfiguraci i
  historických poznámkách, s chybějícím Source of Truth a s nepodloženým demem.
  Opraven také izolovaný testovací helper Writeru, aby při načítání znalostí
  používal testovací stav.
- Opraven výběr `.env`: `load_env()` nyní načítá pouze `.env` vybraného
  workspace/Home a zachovává přednost již nastavených shellových proměnných.
  Regresní test mění pracovní adresář a dokazuje, že náhodný `.env` z něj
  nepřepíše konfiguraci workspace.
- Reviewed follow-up gate nyní při content/review/send kontrole odmítne
  kontakt s ručně zastaveným stavem nebo s aktivní suppression; přidány
  regresní testy pro stavy replied, opt-out, unsubscribe, bounce, lost,
  meeting, closed a suppression.
- Znění ani hash `docs/SOURCE_OF_TRUTH.md` se nezměnily; ověřený SHA-256 je
  `117af12597b4a2566d25e53effb602f3c951b25752088675088b629370c948b9`.
- Opraveno řazení `/api/conversations`: všechna nevyřešená `needs_human`
  vlákna se načtou bez ohledu na stáří; limit 100 platí pouze pro ostatní
  konverzace. Regresní test předtím selhal při 100 novějších uzavřených
  vláknech a nyní ověřuje i načtení uloženého briefu.
- Doplněno deterministické předání pozitivního zájmu a žádostí o schůzku
  včetně češtiny; souhrn zachovává výslovné důkazy zákazníka a prioritu.
  Izolovaný fake-provider test potvrzuje persistenci, zobrazení v dashboardu
  a nulové volání modelu/odesílání.
- Stížnosti a zprávy odkazující na přílohu nyní deterministicky vyžadují
  lidskou kontrolu a nevytvářejí automatickou odpověď. Pokud zpráva přílohu
  zmiňuje, ale provider žádnou přílohu neohlásil, handoff výslovně zaznamená
  `attachment_present=false`; nepředstírá, že soubor byl přijat.
- Neznámý štítek klasifikátoru se již nemění na běžnou otázku. Handler ho
  eskaluje člověku; regresní test ověřuje fail-closed výsledek. Persistenci
  handoffu ověřuje také test s novým `StateManager` nad stejnou izolovanou DB.
- Opraveno načítání konverzací v dashboard API tak, aby žádný nevyřešený
  `needs_human` handoff nezmizel za limitem posledních 100 běžných vláken.
  UI nyní zobrazuje typ zájmu a prioritu handoffu.
- Na dočasné kopii lokální databáze byla bezpečně přehrána migrace v27→v29.
  Všechny existující tabulky zachovaly počty řádků, integrita byla `ok`,
  druhé `init_db()` zůstalo v29 a ověřená restore kopie zůstala v27. v28
  neponechal žádný schválený záznam bez `source_ref`; v29 vytvořil tabulku
  `telephony_call_events` a oba indexy. Jde pouze o rehearsal lokální kopie.

Soubory změněné v této opravné etapě:
`sellbird/agents/writer.py`, `sellbird/personalized.py`, `prompts/writer.md`,
`tests/test_personalized.py`, `tests/test_writer_feedback.py`,
`tests/test_prompt_injection.py`, `tests/test_company_inbox.py`,
`sellbird/config.py`, `tests/test_config_source.py`,
`sellbird/reviewed_sending.py`, `tests/test_reviewed_sending.py` a
`sellbird/sales_handoff.py`, `sellbird/dashboard.py`, `sellbird/web/app.js`,
`tests/test_sales_handoff.py`, `tests/test_dashboard_conversations.py`,
`tests/test_sales_workflow_e2e.py`, `tests/test_compliance_footer.py`,
`tests/test_prospecting_stall.py` a
`docs/FINAL_PRELAUNCH_AUDIT.md`, `docs/PRODUCTION_RUNBOOK.md`,
`docs/PILOT_LAUNCH_CHECKLIST.md`. Ostatní existující pracovní změny zůstaly
nedotčeny.

## Izolovaný E2E scénář

Test `test_discovered_company_to_approved_email_and_human_handoff` používá
syntetickou firmu a SQLite fixture. Discovery běží přes skutečný
`run_discovery()` s fake providerem; profilové kontaktní důkazy jsou přímo
vloženy do testovací DB, nikoli získány crawlerem. Následují kvalifikace,
uložení syntetického kontaktu, preview-only personalizace, skutečné
`stage_preview()`, ruční schválení přes API, fake-provider odeslání, příjem
navázané odpovědi a uložení konverzace do lidského handoffu. Testovací
konfigurace a ověření kontaktu jsou fiktivní; `marketing_permission` zůstává
`not_assessed`, takže test nedokládá právní oprávnění k živému oslovení. Fake
provider neprovádí síťové volání a neodesílá e-mail. Cenová otázka se
nepředává modelu k improvizaci a nevytváří automatickou odpověď.

Tento scénář ověřuje lokální spolupráci komponent, nikoli produkční
konfiguraci, právní základ oslovení, externí doručení ani schopnost konkrétní
osoby převzít handoff.

## Zjištěné blokátory a požadované kroky

1. **Cílová DB:** naposledy známá lokální DB je v27, kód je v29. Lokální
   rehearsal na dočasné kopii prošel; cílovou DB ani její verzi neznáme.
   Operátor musí určit target, získat výslovné povolení k migraci a vytvořit
   ověřenou zálohu na cílovém prostředí podle
   [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md). Produkční
   migrace nebyla provedena. v28 záměrně zneplatní staré knowledge approval bez
   provenance; v29 přidá neaktivní telephony event tabulku.
2. **Cílová konfigurace:** vzdálený efektivní config, Pause All, send kill
   switch a automatizace jsou neznámé. Lokální `sellbird.local.yaml` má SMTP,
   e-mail vypnutý, lidské schválení zapnuté, follow-upy vypnuté a denní
   workflow vypnuté. Tato lokální konfigurace není důkazem stavu produkce.
3. **Zastaralá jednotka:** neinstalovat `sellbird-daily.service`; před
   nasazením musí vlastník zvolit podporovaný proces. Starý `sellbird run` je
   no-op kompatibilní příkaz.
4. **Schránka:** SMTP/IMAP autentizace a Inbox API jsou historicky ověřené;
   neopakovat je bez změny konfigurace/credentials nebo konkrétního selhání.
   Zbývá autorizovaný round-trip mezi vlastními testovacími schránkami:
   odeslání, doručení, kontrolovaná odpověď, IMAP sync, párování a stop-on-reply.
   Před odesláním zobrazit kompletní náhled; bez samostatného schválení
   neodesílat ani testovací e-mail.
5. **Obchodní znalosti:** `docs/SOURCE_OF_TRUTH.md` je uživatelem výslovně
   schválený autoritativní zdroj; jeho znění se nesmí znovu předkládat ke
   schválení. Runtime používá jen relevantní výňatky z jeho připnuté revize.
   Jeho vlastní výslovné výhrady (např. ceny, podmínky, dostupnost funkcí)
   stále znamenají, že konkrétní odpověď vyžaduje člověka. Jiné DB znalosti
   nadále potřebují samostatnou verifikaci a schválení.
   `product_knowledge.md` a `competitive_intel.md` se do agentních promptů
   nenačítají; neschválený skill proto nemůže Source of Truth doplňovat ani
   přepisovat. Bez relevantního plně dostačujícího zdroje se draft nevytvoří
   a věc zůstává člověku. Outbox approval nenahrazuje ověření cílové DB,
   příjemce ani právního oprávnění. Viz
   [KNOWLEDGE_APPROVAL_CHECKLIST.md](./KNOWLEDGE_APPROVAL_CHECKLIST.md).
6. **Odpovědnost a monitoring:** určit operátora, vlastníka handoffu,
   reakční dobu, interní eskalační kanál a denní monitoring. Dashboard
   handoff persistuje a zobrazí, ale nikoho externě neupozorní ani nedokládá,
   že člověk případ převzal.
7. **Follow-up:** ponechat vypnutý. Případné použití povolit až po samostatném
   lidském schválení single-follow-up cesty a ověření cílové konfigurace.
8. **Právní a retenční připravenost:** software v českém přísném režimu
   vyžaduje zdokumentovaný předchozí souhlas nebo podmínky výjimky pro
   skutečného zákazníka; veřejná adresa nestačí. To není právní stanovisko.
   V repozitáři není potvrzená retenční lhůta ani proces pro výmaz/export
   kontaktu; právník musí potvrdit titul oslovení, informační povinnost,
   výmaz, uchování suppression důkazu, zálohy i zpracovatele.

### Právní zdroje a otázky k právníkovi

Relevantní primární zdroje: [GDPR (EU) 2016/679, EUR-Lex](https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng),
[ePrivacy Directive 2002/58/EC, EUR-Lex](https://eur-lex.europa.eu/eli/dir/2002/58/oj/eng),
[zákon č. 480/2004 Sb., e-Sbírka](https://www.e-sbirka.cz/sb/2004/480) a
[FAQ ÚOOÚ k obchodním sdělením](https://uoou.gov.cz/cinnost/obchodni-sdeleni/casto-kladene-otazky-k-zakonu-c-4802004-sb).
Aktuálně načtené FAQ ÚOOÚ (otázky 8, 10 a 13) uvádí, že potenciální zákazník
není zákazníkem pro výjimku podle § 7 odst. 3, veřejně dostupné kontakty nelze
použít k rozesílání nabídek bez předchozího souhlasu nebo této úzké zákaznické
výjimky a žádost o souhlas zaslaná e-mailem je sama obchodním sdělením.
To je výklad dozorového úřadu, ne individuální právní stanovisko; e-Sbírka
neposkytla v tomto ověření strojově čitelný text paragrafu. Jde o technickou
přípravu, nikoli právní posouzení. Právník musí pro
konkrétní cílové země a příjemce určit zejména: zda a kdy lze oslovovat
potenciální zákazníky na veřejně dostupných adresách; jak se liší fyzická
osoba, jmenovaný zaměstnanec a obecná firemní schránka; zda existuje
vymahatelný souhlas nebo skutečný vztah zákazníka a obdobná vlastní služba;
jak splnit GDPR Articles 6, 14, 17 a 21; jak dlouho uchovávat kontakt,
odmítnutí/suppression a auditní důkaz; jaké smlouvy, zpracovatele a
mezinárodní přenosy zahrnují AI, mailbox a verifier. Do potvrzení se
skutečná kampaň neaktivuje.

## Konfigurace a provozní stav

Read-only načtení místní konfigurace potvrdilo: Home je checkout
`/Users/matyasvojan/sellbird`, vybraný soubor je `sellbird.local.yaml`
(není slučován s `sellbird.yaml`), provider `smtp`, `email_enabled=false`,
`human_approval_required=true`, `follow_ups=false`,
`reviewed_sending=false`, `daily_workflow_enabled=false`, provider AI
`claude`. `load_env()` načítá `.env` tohoto Home s `override=False`, takže
již nastavené shellové proměnné mají přednost; YAML a proměnné prostředí jsou
oddělené vrstvy. SMTP/IMAP credential fields jsou vyplněné, jejich hodnoty
nebyly čteny ani vypsány, username se shoduje. Dřívější SMTP/IMAP
autentizace je historicky ověřená, ale tato kontrola nepotvrzuje, že se
konfigurace ani credentials od té doby nezměnily. SMTP je nastaveno na port
465 s implicit TLS; IMAP na port 993 s implicit TLS. Bez změny konfigurace
nebo známého selhání se autentizační test neopakoval.

Read-only SQLite metadata lokální `data/sellbird.db`: `user_version=27`,
`integrity_check=ok`, 34 aplikačních tabulek (35 včetně SQLite `sqlite_sequence`).
Rehearsal proběhl pouze na dvou dočasných
kopiích, které byly po ověření odstraněny; originální DB zůstala v27.
Nejde o ověření produkčního cíle. Dashboard ani heartbeat nebyly spuštěny,
protože `StateManager.init_db()` provádí migrace při startu. Stav Pause All/send
kill switchu vzdálené instance ani předchozí hodnoty z jiného data nejsou
tímto měřením potvrzeny. Produkční config nebyl dostupný ani změněn.

Produkční DB, `.env`, `sellbird.yaml` a `sellbird.local.yaml` nebyly tímto
auditem upravovány. Žádná nová zpráva, kampaň, autopilot ani placená AI
nebyly spuštěny. Všechny nově spuštěné testy používají fixtures, dočasné DB
nebo fake providery. Žádný externí
alertovací kanál nebyl nakonfigurován; při ručním pilotu musí operátor
dashboard kontrolovat a handoffy převzít aktivně.

V tomto pokračování byl `sellbird.yaml` už označen jako změněný pracovní
soubor; jeho obsah jsem neotevíral ani neupravoval. `docs/SOURCE_OF_TRUTH.md`
je lokální necommitnutý soubor; nebyl upraven a jeho SHA-256 odpovídá
runtime pinu. `.env`, `sellbird.local.yaml` a `data/sellbird.db` nebyly
testy zapisovány.

## Testy

- `.venv/bin/pytest -q -m 'not real_claude_cli'` — **PASS**, 4,437 passed,
  23 skipped, 3 deselected, 19,039 warnings in 280.52s. Sada používá
  fixtures, dočasné databáze a fake providery; skutečné Claude CLI testy jsou
  vyloučeny. Jde o poslední zaznamenaný kompletní běh z předchozího ověřování,
  nikoli o opakování v této etapě. První běh odhalil dvě zastaralá očekávání automatické odpovědi
  místo handoffu; očekávání byla upravena na bezpečné předání člověku a
  závěrečný kompletní běh prošel.
- `.venv/bin/pytest -q tests/test_sales_handoff.py tests/test_dashboard_conversations.py tests/test_sales_workflow_e2e.py`
  — **PASS**, 88 passed. Ověřuje deterministickou klasifikaci, persistentní
  handoff, zachování starých nevyřešených handoffů a jejich zobrazení bez
  volání modelu nebo skutečného odesílání.
- `.venv/bin/pytest -q tests/test_compliance_footer.py::test_campaign_text_counts_as_ours_without_an_outbox_row tests/test_prospecting_stall.py::test_positive_interest_after_handoff_is_routed_to_a_human`
  — **PASS**, 2 passed. Zachovává kontroly footer/suppression a ověřuje, že
  pozitivní zájem po opětovném otevření konverzace nejde do automatické
  odpovědi.
- `.venv/bin/pytest -q tests/test_reviewed_sending.py tests/test_communication_previews.py tests/test_config_source.py tests/test_config_extra.py`
  — **PASS**, 88 passed, 532 warnings in 9.95s. Pokrývá reviewed follow-up,
  stop/suppression, preview a config/env precedence.
- `.venv/bin/pytest -q tests/test_config_source.py tests/test_config_extra.py tests/test_config.py`
  — **PASS**, 26 passed. Ověřuje workspace `.env`, shell precedence a
  konfigurační výběr.
- `.venv/bin/pytest -q tests/test_personalized.py tests/test_writer_feedback.py tests/test_writer_email_rules.py tests/test_prompt_injection.py`
  — **PASS**, 133 passed. Ověřuje promptové hranice Writeru, Source of Truth,
  canary hodnoty, fail-closed chování, náhledy a zákaz nepodložené nabídky.
- `.venv/bin/pytest -q tests/test_company_inbox.py` — **PASS**, 38 passed.
  Ověřuje legacy Writer sekvenci pro firemní inbox s izolovaným knowledge
  stavem.
- `.venv/bin/python -m compileall -q sellbird tests` — **PASS**.
- `node --check sellbird/web/app.js` — **PASS**.
- `git diff --check` — **PASS**.
- Read-only kontrola relativních Markdown odkazů — **PASS**, 33 dokumentů,
  0 chybějících odkazů.
- Kontrola připnutého Source of Truth — **PASS**, SHA-256 odpovídá schválené
  revizi.
- `.venv/bin/python -m pytest -q tests/test_sales_handoff.py tests/test_sales_workflow_e2e.py tests/test_handoff.py`
  — **PASS**, 91 passed. Zahrnuje nové testy stížností, přijaté/chybějící
  přílohy, neznámé klasifikace, idempotenci a persistenci handoffu po restartu.
- `.venv/bin/python -m pytest -q tests/test_zoho_mail.py tests/test_outbox_native.py tests/test_sales_workflow_e2e.py tests/test_sales_handoff.py tests/test_handoff.py tests/test_dashboard_conversations.py tests/test_do_not_contact.py tests/test_reviewed_sending.py tests/test_compliance_footer.py`
  — **PASS**, 592 passed, 0 failed, 4,069 warnings in 32.10s. Jde o cílený
  běh unit/integration/simulated E2E testů s fake providerem; neodesílá poštu.

`telephony_call_events` pochází z migrace v29; předchozí repozitářový audit
doložil odstraněný experimentální signed-telephony endpoint. V tomto
checkoutu nebyl nalezen runtime konzument; tabulka zůstala nedotčena a není
důkazem aktivní telefonní integrace.

V tomto pokračování byly změněny `sellbird/sales_handoff.py`,
`sellbird/agents/handler.py`, `tests/test_sales_handoff.py`,
`tests/test_sales_workflow_e2e.py`, `tests/test_handoff.py` a tři provozní
dokumenty. Předchozí necommitnuté změny zůstaly zachovány.

Skutečné odeslání/doručení, řízená odpověď na odeslanou testovací zprávu,
její úplné zpracování v R FLOW, produkční DB/UI a právní oprávnění konkrétního
kontaktu nebyly ověřeny; historická autentizace a synchronizace tyto důkazy
nenahrazují.

**Závěr: NOT READY.** Pilot lze znovu posoudit až po uzavření výše uvedených
lidských a cílově-provozních blokátorů.
