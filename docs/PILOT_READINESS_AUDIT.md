# R FLOW — audit připravenosti na e-mailový pilot

## Verdikt: NOT READY

R FLOW je akviziční a e-mailová komunikační platforma. Tento audit se týká
jejího e-mailového workflow; jiný komunikační kanál není součástí launch scope.
Aktivní SQLite nebyla změněna. Testy používají izolované SQLite databáze a
mockované poskytovatele.

## Závažné blokátory

| Závažnost | Nález a důkaz | Podmínka pro uzavření |
|---|---|---|
| **CRITICAL** | **Aktivní SQLite je v27, kód očekává v29.** `StateManager.init_db()` migruje automaticky; dashboardové endpointy jej volají. Otevření dashboardu může změnit schéma. Migrace aktivní DB nebyla provedena. | Před prvním spuštěním po nasazení vytvořit a ověřit zálohu, provést řízené nasazení v29 a ověřit schéma, integritu, obnovu a počty řádků podle [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md). |
| **CRITICAL** | **Není lidsky schválená znalostní báze pro zákaznické odpovědi.** Deset původních kandidátních souborů bylo odstraněno; zachované zdroje i případné starší DB výňatky vyžadují kontrolu. Produkční obsah DB se v tomto ověření nečetl. Bez relevantní schválené znalosti workflow předá dotaz člověku místo vymýšlení odpovědi. | Člověk ověří autoritu a každé tvrzení, schválí pouze potřebné výňatky a ověří jejich aktuálnost na cílovém hostu. Importer povoluje pouze `skills/communication_knowledge.local.md`; nové položky zůstávají pending/unverified. Viz [KNOWLEDGE_APPROVAL_CHECKLIST.md](./KNOWLEDGE_APPROVAL_CHECKLIST.md). |
| **CRITICAL** | **Žádný živý pilotní průchod nebyl ověřen.** Testy používají mocky; nebylo ověřeno připojení reálné schránky, skutečný zákaznický příjem zprávy ani reálné předání člověku. | Před e-mailovým pilotem provést provozní kontrolu s povoleným operátorem a schváleným testovacím kontaktem. Každý skutečný e-mail vyžaduje samostatný souhlas a lidské schválení; tento audit nic neposílal. |

## Další rizika

| Závažnost | Nález | Dopad / potřebná akce |
|---|---|---|
| **HIGH** | SMTP/IMAP autentizace ani provider round-trip nebyly v tomto ověření provedeny. Efektivní lokální konfigurace má e-mail vypnutý; stav vzdálené nebo jiné produkční instance není znám. | Před e-mailovým pilotem ověřit připojení a omezený provozní tok pouze po výslovném schválení vlastní testovací schránky; nepovolit automatické odesílání. |
| **HIGH** | Obchodní obsah potřebný pro pilot je `pending_human_review` / `unverified`; patří sem modely spolupráce, ceny, kredit, tvrzení o funkcích, případová studie a roadmapa. | Použít pouze potřebné výňatky po lidském ověření a schválení. Kreditové podmínky a individuální nabídky vždy předat člověku. |
| **MEDIUM** | Monitoring je dostupný v dashboardu a aktivitách, nikoli jako externí alerting nebo automatické SLA. | Pro jednoho zákazníka provádět kontrolu operátorem v každém pracovním dni a před/po každé synchronizaci; odpovědnost a reakční dobu musí určit člověk. |
| **MEDIUM** | `api/activity` vrací nejvýše posledních 100 akcí; neověřil se externí export/retence auditních událostí. | Před rozšířením pilotu definovat export a uchování provozních záznamů. |
| **HIGH** | Repozitář obsahuje `deploy/systemd/sellbird-daily.service`, který spouští vyřazené `sellbird run --daily-only`; příkaz je kompatibilní no-op a není heartbeat. | Jednotku neinstalovat. Před jakýmkoli systemd nasazením ji musí odpovědná osoba nahradit ověřenou službou pro podporovaný ruční dashboardový provoz. |

Schvalování znalostí se před pilotem týká pouze zachovaných výňatků, které se
mají skutečně použít. Smazané kandidátní soubory nelze stageovat; žádný obsah
z nich nesmí být obnoven ani použit. Případné starší výňatky v DB je nutné
ověřit read-only na cílovém hostu.

## Stav při auditu

- SQLite snapshot: **v27**, `PRAGMA integrity_check = ok`.
- Lokální e-mailový provider: `smtp`; efektivní konfigurace má e-mail vypnutý
  a `require_approval = true`. SMTP/IMAP nebyly živě kontaktovány; žádná zpráva
  nebyla odeslána a Inbox/Outbox round-trip ověřen nebyl.
- Odpovědi: režim `manual_review`; automatické zpracování i automatické
  odpovědi jsou vypnuté. Pause All ani globální send kill switch nejsou aktivní.
- Automatické odesílání není povoleno; e-mail vyžaduje lidské schválení.
- AI budget je v lokálním stavu `disabled`; nebylo provedeno žádné AI volání.
  Tento stav není důkazem konektivity ani rozpočtového pokrytí všech modelů.
- Kandidátní dokumenty: deset původních souborů je odstraněno a složka
  neobsahuje jejich náhrady. Runtime znalosti ani stav cílové DB nebyly v této
  fázi změněny; žádné znalosti nebyly automaticky schváleny.

## Migrace v27 → v29

Rehearsal proběhl pouze na jednorázové kopii vytvořené SQLite online backup
API. Kopie aktivní v27 DB se úspěšně migrovala přes v28 do v29, zachovala počty
řádků i hodnoty ve společných sloupcích, prošla `integrity_check` a obsahovala
všech devět provenance/review polí.
Migrace v29 je historicky zapsaná a podle pravidla migrací ji nelze přepisovat
ani odstranit; její databázový artefakt není napojený na aplikační endpoint,
dashboard ani workflow. Opakované `init_db()` bylo idempotentní. Vynucené
přerušení v28 v izolovaném testu potvrdilo rollback na v27; nový regresní test
vynutil pozdější chybu ve v29 a ověřil rollback celé transakce na v27 bez
částečného v28 schématu. Po odstranění syntetické chyby migrace uspěla.
Obnova oddělené pracovní kopie ze snapshotu je ověřována testem backupu.
Aktivní DB zůstala v27; její migrace ani obnova nebyla provedena.

Migrace přidává devět polí pro zdroj/review znalostí a index. Starší schválené
znalosti bez `source_ref` demotuje na `approved=0`, `review_status='pending'`;
nic neschvaluje. Záloha je nutná, protože neexistuje automatická down-migrace.
Další podrobnosti a recovery jsou v [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md).

## Znalosti a schvalovací proces

- Importní allowlist omezuje cesty, odmítá symlinky/cesty mimo povolený root a
  citlivé kandidáty; stageování ukládá `approved=0`, `pending`, `unverified`.
- U importovaných dokumentů se ukládá zdroj, cesta, sekce a hash celého
  dokumentu. Změna zdrojového souboru zneplatní jeho dříve schválené výňatky.
- Odpovědi vybírají jen schválené, ověřené a stále aktuální znalosti.
- Schválení/odmítnutí v dashboardu vyžaduje autentizovaný operátorský endpoint
  a probíhá po jedné položce.
- **Oprava provedená v tomto auditu:** `StateManager.save_knowledge_entry()`
  již nepřijímá `approved` ani `verification_status`; každý běžný zápis je
  vynuceně pending/unverified. Schválení vyžaduje samostatný review krok.
- Přímý zápis do SQLite nebo volání interní review metody z jiného důvěryhodného
  kódu zůstává privilegovanou operací; dashboard token není ochranou proti
  procesu s přístupem k souborům/databázi. Pilotní proces proto musí omezit
  lokální přístup a neschvalovat znalosti automatizací.

## Bezpečnostní kontroly a monitoring

Pokryto relevantními regresními testy:

- Pause All, nezávislé automatizační přepínače a výchozí vypnuté automatické
  zpracování/odpovědi.
- Lidské schválení Outboxu, opětovná kontrola před odesláním, zastavení po
  odpovědi, deduplikace a blokování potlačených adres.
- Bezpečné selhání AI/provideru, neúspěšné odeslání bez automatického opakování,
  ochrana proti souběžnému nebo zastaralému Outbox claimu.
- Přihlašovací token dashboardu a odmítnutí cross-site požadavků.
- Cost-control: výchozí deaktivace, neznámé/neschválené ceny blokují rezervaci.
- Cost-control regressiony navíc ověřují atomickou rezervaci pod SQLite write
  lockem, započítání nevyřízených rezervací při restartu, ochranu souběžných
  kontrol a konzervativní účtování selhání/retry. Tato kontrola používá pouze
  testovací ceny a fake Codex subprocess; produkční AI nebyla volána.

Provozní přehled lze sestavit z:

| Endpoint | Co poskytuje |
|---|---|
| `/api/today` | Počty firem/prospektů, čekající Outbox/handoffy a stav pipeline. |
| `/api/system/status` | Stav API, SQLite, poslední synchronizace Inboxu, Pause All, kill switch a Outbox. |
| `/api/operator/status` | Automatizační přepínače, režim odpovědí a počet rozpracovaných odeslání. |
| `/api/inbox` | Zprávy, počty podle Inbox složek a historii synchronizací. |
| `/api/outbox` | Čekající, schválené, odeslané, selhané či zrušené zprávy a send pause. |
| `/api/usage` | Zaznamenané AI použití/rozpočtové údaje; živé předplatné může vyžadovat externí kontrolu. |
| `/api/activity` | Auditní akce, nejvýše posledních 100 záznamů. |

Tyto endpointy nejsou náhradou alertingu. Status endpoint je read-only, zatímco
většina dashboardových operací volá `init_db()` a může spustit migraci.

## Testy a omezení důkazů

Izolované relevantní integrační/E2E/bezpečnostní sady byly spuštěny společně
a prošly:

```text
.venv/bin/pytest -q tests/test_state.py tests/test_knowledge_ingest.py tests/test_sales_handoff.py tests/test_sales_workflow_e2e.py tests/test_operator_center.py tests/test_reply_autonomy.py tests/test_ai_cost_control.py tests/test_security_defaults.py tests/test_outbox_native.py tests/test_outbox_claim.py tests/test_outbox_review.py tests/test_suppressions.py tests/test_dashboard_conversations.py tests/test_pilot.py tests/test_reviewed_sending.py tests/test_backup.py tests/test_czech_outreach_security.py tests/test_dashboard_auth.py tests/test_dashboard_live_status.py tests/test_codex_e2e.py
```

Dodatečně proběhl celý bezpečný repository suite bez testů označených
`real_claude_cli`:

```text
pytest -q -m 'not real_claude_cli'
4390 passed, 23 skipped, 3 deselected, 18769 warnings in 277.75s
```

Z toho 3 testy byly záměrně vyloučeny markerem `real_claude_cli`, aby se
neprováděla živá AI volání. Zbývajících 23 testů bylo přeskočeno podle
testovacích podmínek. Varování jsou převážně deprecation warnings používaných
asyncio/pytest-asyncio API v Pythonu 3.15; poslední výpis také obsahuje
deprecation warning pro `asyncio.iscoroutinefunction()` v `sellbird/extensions.py`.
Testovací e-mailové providery a AI jsou mockované nebo lokálně nahrazené.

Nebyl proveden: produkční upgrade, skutečné odeslání, živé AI volání ani pilot.
Proto verdikt zůstává **NOT READY**.
