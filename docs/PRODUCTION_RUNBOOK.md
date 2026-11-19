# R FLOW — produkční provozní runbook

## Stav

**NOT READY — runbook je přípravný a pilot není aktivován.** Tento dokument
neopravňuje k produkční migraci, změně konfigurace, živému e-mailu, placené AI
ani autonomní akvizici. Aktuální rozhodnutí a důkazy jsou v
[FINAL_PRELAUNCH_AUDIT.md](./FINAL_PRELAUNCH_AUDIT.md).

## Provozní model

R FLOW nemá běžet jako autonomní heartbeat. `sellbird run` je vyřazený no-op;
jednotku `deploy/systemd/sellbird-daily.service` neinstalujte. Podporovaný
ruční proces je dashboard:

```bash
source .venv/bin/activate
sellbird dashboard
```

Spusťte jej pouze po ověření cílového hostu, migrace/zálohy a konfigurace.
Dashboardová inicializace může zavolat `StateManager.init_db()` a tím
automaticky provést schémovou migraci. Nepoužívejte produkční DB pro
rehearsal ani test.

## Před spuštěním — vyžadované brány

- [ ] Určen cílový host, vlastník provozu, operátor a vlastník obnovy.
- [ ] Získáno výslovné povolení k případné produkční migraci.
- [ ] Zjištěna aktuální DB verze read-only; aktuální lokální
  `data/sellbird.db` má `user_version=27`, `integrity_check=ok`, 34 aplikačních
  tabulek (35 včetně SQLite `sqlite_sequence`).
  To neověřuje produkční/cílovou DB; aktuální kód obsahuje migrace do v29.
- [x] Lokální v27→v29 migration rehearsal prošel výhradně na dočasných
  kopiích: integrity `ok`, počty řádků stávajících tabulek zachované,
  opakované `init_db()` idempotentní, restore kopie zůstala v27. Temp kopie
  byly odstraněny; cílová DB tím ověřena nebyla.
- [ ] Vytvořena nová záloha na zabezpečeném úložišti, ověřen
  `PRAGMA integrity_check` a obnova na cílovém prostředí. Tato produkční
  záloha stále chybí.
- [ ] Cílová konfigurace zkontrolována bez výpisu secretů; e-mail,
  automatizace, AI a operátorské controls jsou ve schváleném stavu.
- [ ] Lokálně je vybrán `sellbird.local.yaml` (nahrazuje base config,
  neslučuje se s ním): SMTP, email disabled, ruční approval enabled,
  follow-ups/reviewed sending/daily workflow disabled, provider AI `claude`.
  SMTP používá port 465 (implicit TLS), IMAP port 993 (implicit TLS);
  credential fields jsou přítomné a uživatelská jména se shodují, jejich
  hodnoty nebyly zobrazeny; aktuální connectivity nebyla znovu testována.
  Historická autentizace je uvedena níže. `.env` se načítá z
  vybraného Home a shellové proměnné mají přednost. Toto není
  cílová/produkční konfigurace ani povolení použít přítomné credentials.
- [ ] `docs/SOURCE_OF_TRUTH.md` je již uživatelem výslovně schválený
  autoritativní zdroj; nepožadovat jeho opětovné schválení ani měnit jeho
  obsah. Jeho výslovné výhrady a neúplné obchodní údaje zůstávají závazné a
  jejich konkrétní mezery se předávají člověku.
- [ ] Pokud pilot potřebuje další DB znalosti nad rámec Source of Truth,
  každá potřebná položka je individuálně ověřena, schválena a aktuální;
  odstraněné kandidáty neobnovovat. Runtime fail-closed gate blokuje
  `product_knowledge.md` / `competitive_intel.md` a bez relevantní schválené
  znalosti nevytvoří konverzační odpověď ani Writer draft. Writer a
  personalizované preview dostávají produktová fakta pouze z připnutého Source
  of Truth; produktová konfigurace a staré Scout poznámky nejsou důkazem.
  Chybějící nebo změněný Source of Truth blokuje volání modelu. Stav cílové DB
  ani souhlas s aktivací AI se tím automaticky nepotvrzují.
- [ ] Ověřeno oprávnění k oslovení každého příjemce a schválen obsah.
- [ ] Odpovědná osoba autorizovala konkrétní testovací schránku a případný
  testovací e-mail.
- [x] Historicky proběhla SMTP autentizace přes Zoho TLS/465, IMAP
  autentizace po zapnutí IMAP, synchronizace 4 zpráv, uložení do SQLite
  a ověření Inbox API. Tyto výsledky platí pro tehdejší test a konfiguraci.
- [ ] Skutečné odeslání, doručení do druhé vlastní schránky a řízený reply
  round-trip zatím doloženy nejsou. Neopakovat SMTP/IMAP autentizaci bez
  změny konfigurace/credentials nebo konkrétního selhání. Pokud takový důvod
  nastane, nový externí login vyžaduje autorizaci a `sellbird smtp test`
  neposílá zprávu.
- [ ] Pause All, send kill switch a Outbox lidské schválení byly otestovány v
  izolovaném prostředí.
- [ ] Follow-upy zůstávají vypnuté, pokud nebyla samostatně schválena
  čtyřčeskopracovnědenní reviewed cesta.

Pro detailní migraci použijte
[PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md). Nepokračujte
na další krok, pokud některá brána chybí.

Read-only kontrola tohoto checkoutu potvrdila vybraný soubor
`sellbird.local.yaml` a metadata lokální DB `user_version=27`,
`integrity_check=ok`, 34 aplikačních tabulek (35 včetně SQLite `sqlite_sequence`).
Samostatná migrace kopie v27→v29, opakovaný
start a restore z kopie byly ověřeny; originál zůstal v27. `.env`,
`sellbird.local.yaml` ani původní DB nebyly změněny; tajné hodnoty ani
zákaznické řádky nebyly vypsány.

### E-mailový round-trip — autentizace už historicky ověřena

1. Historické ověření potvrdilo SMTP/IMAP autentizaci a načtení 4 zpráv do
   SQLite/Inbox API. Neprokazuje odeslání, doručení ani reply na konkrétní
   zprávu; autentizaci neopakujte bez změny konfigurace/credentials nebo
   konkrétní chyby.
2. Před round-tripem ověřte, že jsou k dispozici dvě vlastní testovací
   schránky a neprodukční konfigurace, aniž byste vypisovali credentials.
   Pokud to nelze bezpečně potvrdit, nepřipojujte ani neodesílejte.
3. Samostatně autorizujte jednorázové odeslání. Před sendem operátorovi
   zobrazte celý recipient, subject a body; odešlete pouze do druhé vlastní
   testovací schránky, nikdy na skutečný prospect.
4. Ověřte provider Message-ID/přijetí, doručení v přijímací schránce, její
   odpověď, IMAP sync, deduplikaci, threading, zápis do DB, správné přiřazení,
   stop-on-reply, klasifikaci a případný dashboard handoff. Po restartu
   potvrďte persistenci.
5. Bez úspěšného průchodu těchto kroků zůstává round-trip NOT VERIFIED.
   Autopilot, kampaně a follow-up ponechte vypnuté.

Konfigurační precedence: vybraný YAML soubor je autoritativní (lokální
override v checkoutu nahrazuje base soubor, nejde o YAML merge). `load_env()`
načte `.env` z Home s `override=False`, takže již nastavené shellové
proměnné mají přednost. SMTP/IMAP credentials jsou samostatná vrstva; jejich
přítomnost neprokazuje, že proběhla autentizace.

## Záloha, rehearsal a řízená migrace

Následující příkazy jsou přípravné pro autorizovaný cílový host; v tomto
auditu nebyla spuštěna produkční záloha ani migrace. Lokální rehearsal v27→v29
proběhl na kopii. Před startem v cílovém prostředí musí vlastník určit přesný
DB locator a cestu; self-hosted default je SQLite
`<workspace>/data/sellbird.db`. Dashboard i aplikační start mohou při
`StateManager.init_db()` automaticky migrovat.

```bash
sellbird backup --to /absolute/secure/path/rflow-before-v29-UNIQUE.db
```

Záloha musí jít do nové cesty a být ověřena. Rehearsal vždy provést na další
kopii, nikdy na záloze ani cílové DB:

```bash
python -c 'from sellbird.backup import backup_database; backup_database("/absolute/secure/path/rflow-before-v29-UNIQUE.db", "/absolute/secure/path/rflow-v29-rehearsal-UNIQUE.db")'
python -c 'import asyncio; from sellbird.state import StateManager; asyncio.run(StateManager("/absolute/secure/path/rflow-v29-rehearsal-UNIQUE.db").init_db())'
```

Před/po ověřit `PRAGMA user_version`, `PRAGMA integrity_check`, zachování
počtů řádků a idempotentní opakování. Teprve po výslovném povolení a údržbovém
okně zastavit všechny procesy a spustit podporovaný dashboard na cílové DB.
První inicializace může migrovat v27→v29.

V této verzi v28 přidává knowledge provenance/review pole a zneplatňuje
historické `approved=1` záznamy bez `source_ref`; musí být znovu ověřeny
standardním approval procesem. v29 přidává prázdnou tabulku
`telephony_call_events` a dva indexy; není to aktivace telefonní integrace.
Rehearsal ověřil pouze aktuální lokální kopii a tento očekávaný výsledek.

Neexistuje bezpečná down-migrace. Při chybě zastavit procesy, zachovat
selhanou DB jako diagnostickou kopii a obnovit pouze předem ověřenou zálohu
podle schváleného postupu. Neprovádět opakované pokusy bez odstranění příčiny.

## Ruční pilotní cyklus

1. Ověřit `/api/system/status`, `/api/operator/status`, integritu DB, poslední
   Inbox sync a send pause. Pokud je údaj neznámý nebo zastaralý, zastavit.
2. Spustit pouze ručně povolenou akviziční operaci; před placeným discovery
   odsouhlasit odhad nákladů. V tomto auditu live discovery neproběhlo.
3. U každé firmy ověřit identitu, zdroje, kontaktní adresu, deliverability a
   doložený právní titul. Veřejně nalezený kontakt není souhlas.
4. Připravit personalizovaný preview až po uzavření knowledge runtime gate a
   zkontrolovat jeho citace i tvrzení. Preview-only záznam není Outbox položka.
5. Zkontrolovat Outbox, příjemce, text, soulad, duplicitu, suppression,
   approval a aktuální send gates. Schválit jednotlivě, nikdy hromadně.
6. Synchronizovat Inbox. Ověřit deduplikaci, threading, stop-on-reply,
   odhlášení a případné bounce. Neznámý obsah nebo příloha vyžaduje člověka.
7. Zákaznické odpovědi mohou být pouze návrhy v Outboxu. Cenové, smluvní,
   technické, právní, citlivé nebo nepodložené otázky předat určenému člověku.
   Stížnosti, zprávy s přílohou a zprávy odkazující na nepřijatou přílohu
   také vyžadují lidskou kontrolu; neznámá klasifikace se předává člověku.
8. Po každé zprávě zkontrolovat stav Outbox/Inbox, handoff, akce a send pause.

V pilotu nezařazovat follow-up. Pokud bude později výslovně schválen, smí jít
nejvýše o jedinou reviewed připomínku po čtyřech českých pracovních dnech bez
odpovědi, bez odmítnutí/suppression a po kontrole celé konverzace. Legacy
vícekrokový sequence workflow nepoužívat.

## Monitoring a incident

Dashboard je lokální operátorský přehled, ne externí alerting ani SLA.
`/api/activity` vrací omezený počet posledních událostí; určete oddělené
retention/export pravidlo mimo tento dokument. Každý pracovní den operátor
ověří Inbox, pending/approved/sent/failed/cancelled Outbox, `needs_human`,
AI budget, poslední synchronizaci a provozní chyby.

`/api/system/status` kontroluje čitelnost SQLite, výsledek posledního
on-demand Inbox syncu, Pause All, sending pause, Outbox a poslední auditní
události. Neověřuje SMTP/IMAP autentizaci, doručitelnost, AI login ani
background worker (žádný není v provozu), a externí kritická upozornění nejsou
nastavena. Nevyřešené handoffy jsou nyní prioritně vráceny dashboard API i
při více než 100 novějších běžných konverzacích, ale systém neposílá
notifikaci operátorovi. Pilot vyžaduje určeného člověka, který dashboard
kontroluje v dohodnuté periodě; do té doby nelze tvrdit, že handoff byl
převzat.

Za kritický stav považujte chybu nebo zastaralý výsledek Inbox syncu,
nečitelnou DB, neznámý stav Pause All/send kill switchu, nečekanou schválenou
či `sending` Outbox položku, provider/AI chybu nebo handoff bez vlastníka.
V každém takovém případě zastavte práci a použijte níže uvedený postup
Pause All; žádný status panel neobchází send-time kontroly.

## Právní titul, retenční lhůty a výmaz

Implementace obsahuje fail-closed gate s evidence pro souhlas nebo omezenou
zákaznickou výjimku a ukládá opt-out/suppression. To neověřuje právní
dostatečnost konkrétního kontaktu ani kampaně. Provozní retenční plán,
automatické mazání kontaktů a self-service postup pro žádost o výmaz/export
nejsou doloženy; před pilotem určete správce, retenční lhůty podle účelu,
postup pro žádosti subjektů, přístup k zálohám, pravidla zachování minimální
suppression evidence a odpovědnost zpracovatelů. Neprovádějte ruční SQL DELETE:
nejprve nechte právníka určit, které auditní, konverzační a suppression záznamy
je nutné zachovat nebo anonymizovat. Ověřte aktuální předpisy a konkrétní
scénář s právníkem podle oficiálních zdrojů a otázek v
[závěrečném auditu](./FINAL_PRELAUNCH_AUDIT.md).

### Okamžité zastavení

1. Zapnout **Pause All** v Operator Center.
2. Zapnout globální **Sending pause / kill switch**.
3. Zastavit dashboardový a všechny další R FLOW procesy.
4. Pokud byl použit externí campaign/provider, pozastavit jej také přímo u
   providera.
5. Zachovat DB, Outbox a auditní záznamy. Nic nemažte ani nemigrujte.
6. Neobnovovat odesílání, dokud člověk neurčí příčinu, ověří čekající
   zprávy/suppression a neschválí obnovení.

Při nejasném výsledku SMTP položku znovu neposílat; nejprve ověřit Sent folder
a stav provideru. Selhání AI musí skončit bez improvizovaného návrhu a s
eskalací.

## Obnovení provozu

- Získat lidské schválení incident ownera.
- Ověřit opravu na izolované DB/testovacím provideru.
- Zkontrolovat konzistenci Outboxu, Inboxu, suppression a historii; neobnovovat
  automaticky nevyřízené AI rezervace.
- Ověřit efektivní konfiguraci a lidské schválení.
- Pause All a kill switch vypínat odděleně a až po kontrole.
- Obnovit nejprve jednu ruční operaci a znovu vyhodnotit stav před dalším
  krokem.

## Obnova/ukončení

Restore proveďte pouze po zastavení všech zapisujících procesů, z ověřené
zálohy, podle [docker.md — backups](./docker.md#backups). Ověřte integritu,
DB verzi a shodu kódu se schématem. Neukončujte pilot smazáním historie,
potlačení ani důkazů o schválení; vypněte automatizace, Pause All a sending,
uzavřete čekající handoffy a vytvořte ověřenou zálohu.

## Poslední lokální ověření

Bezpečná sada `.venv/bin/pytest -q -m 'not real_claude_cli'` skončila
4,437 passed, 23 skipped, 3 deselected a 19,039 warnings. Cílené
`.venv/bin/python -m pytest -q tests/test_sales_handoff.py tests/test_sales_workflow_e2e.py tests/test_handoff.py`
skončilo 91 passed. Jde o izolované testy s dočasnou SQLite a fake providerem,
nikoli o důkaz živého doručování nebo provozní notifikace. Nové testy pokrývají
stížnost, přijatou i chybějící přílohu, neznámou klasifikaci a persistenci
handoffu po restartu. Cílová DB, aktuální live connection status, round-trip
a lidské převzetí zůstávají neověřené.

V tomto pokračování proběhl také cílený test:
`.venv/bin/python -m pytest -q tests/test_zoho_mail.py tests/test_outbox_native.py tests/test_sales_workflow_e2e.py tests/test_sales_handoff.py tests/test_handoff.py tests/test_dashboard_conversations.py tests/test_do_not_contact.py tests/test_reviewed_sending.py tests/test_compliance_footer.py`
— 592 passed, 0 failed. Je to výhradně fake-provider/izolovaný test; historická
SMTP/IMAP autentizace a synchronizace jsou samostatný důkaz, nikoli tento běh.
