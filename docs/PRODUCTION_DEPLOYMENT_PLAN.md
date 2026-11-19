# Plán nasazení SQLite v27 → v29

Stav ověření tohoto plánu byl aktualizován **2026-11-17**. Přechod v27→v29
byl nacvičen pouze na jednorázové kopii lokální databáze; živá databáze nebyla
změněna. Aktivační report shrnuje důkazy i zbývající lidské brány:
[PRODUCTION_ACTIVATION_REPORT.md](./PRODUCTION_ACTIVATION_REPORT.md).

## Aktuální stav a bezpečnostní pravidla

- Aktivní SQLite byla při auditu pouze čtena: `user_version = 27`.
- Kód nyní obsahuje migrace v28 a v29; ani jedna nebyla na aktivní DB spuštěna.
- Kód volá `StateManager.init_db()` při běžné práci; dashboardové endpointy
  ji také volají. První inicializace dashboardu může migraci spustit automaticky.
- Migrace probíhá uvnitř `BEGIN IMMEDIATE` a zapisuje `user_version` v téže
  transakci. Při chybě se transakce vrací zpět.
- Rehearsal na dočasné kopii aktivní v27 DB dokončil přechod do v29, druhé
  idempotentní spuštění, kontrolu integrity a zachování počtů i hodnot ve
  společných sloupcích. Původní databáze zůstala v27 a beze změny.
- Izolované regresní testy vynucují selhání v28 a pozdější selhání v29.
  Ověřují návrat transakce na původní verzi, odstranění částečného v28 schématu
  a následnou úspěšnou opakovanou migraci.
- Obnova pracovní kopie ze snapshotu je pokryta `tests/test_backup.py`;
  nešlo o obnovu aktivní DB.
- Není zde down-migrace. Návrat znamená obnovení ověřené zálohy po zastavení
  všech procesů.
- Nevyřízená AI rozpočtová rezervace se při restartu neuvolní: počítá se jako
  celý dosud nevyúčtovaný odhad. Před opětovným povolením AI musí operátor
  ověřit, zda stále běží původní požadavek; žádná automatická obnova rezervace
  ani reset rozpočtu se neprovádí.

## Co v28 a v29 změní

Migrace v28 přidá do `knowledge_entries` devět polí pro zdroj, původní soubor,
sekci, hash, čas ingestu a lidské review a vytvoří review index. Výchozí
ověření je `unverified` a review je `pending`. Starší záznam, který měl
`approved=1` a nemá `source_ref`, se demotuje na `approved=0`,
`review_status='pending'`. Migrace nic automaticky neschvaluje.

Migrace v29 je historicky zapsaná ve schématu. Podle pravidla `MIGRATIONS`
se vydané migrace nepřepisují ani neodstraňují; případná nová DB proto může
obsahovat nevyužitou legacy tabulku z této migrace. Aktuální aplikace k ní
nemá route, zapisovací/čtecí workflow ani dashboardovou funkci. Nejde o aktivní
integrační schopnost ani o podmínku e-mailového launch.

`init_db()` také idempotentně doplňuje chybějící `input_tokens` a
`output_tokens` v `ai_budget_reservations`. Tato oprava je oddělená od hlavní
migrační transakce a při dalším startu se znovu zkontroluje.

WAL režim se nastavuje před migrační transakcí, proto může tato provozní
nastavení přetrvat i při rollbacku migrace. Schéma a migrační data se však
vracejí v transakci.

## Před nasazením

1. Naplánovat údržbové okno a určit člověka odpovědného za obnovu.
2. Ověřit volné místo na disku a připravit existující zabezpečené úložiště
   záloh včetně kopie mimo tento počítač.
3. Použít správné virtuální prostředí:

   ```bash
   source .venv/bin/activate
   ```

4. Vytvořit novou, neexistující cestu pro zálohu. Backup příkaz odmítá
   přepsat starší soubor a provádí `PRAGMA integrity_check`:

   ```bash
   sellbird backup --to /absolute/secure/path/rflow-before-v29-UNIQUE.db
   ```

   Nahradit `UNIQUE` ručně zvoleným časovým identifikátorem. Uložit výstup
   příkazu a zkopírovat ověřenou zálohu také mimo host.

5. Zálohu ověřit rehearsalem na **nové kopii**, nikdy na záloze ani aktivní DB:

   ```bash
   python -c 'from sellbird.backup import backup_database; backup_database("/absolute/secure/path/rflow-before-v29-UNIQUE.db", "/absolute/secure/path/rflow-v29-rehearsal-UNIQUE.db")'
   python -c 'import asyncio; from sellbird.state import StateManager; asyncio.run(StateManager("/absolute/secure/path/rflow-v29-rehearsal-UNIQUE.db").init_db())'
   ```

   Z rehearsal kopie ověřit `PRAGMA user_version = 29`,
   `PRAGMA integrity_check = 'ok'`, všech devět polí v28, tabulku a indexy v29
   a nezměněné počty původních řádků. Ověřit i obnovu samostatné pracovní kopie
   ze snapshotu. Druhé volání `init_db()` musí být beze změny.

6. Potvrdit, že nebyla aktivována žádná automatizace, e-mailový autopilot ani
   automatické schvalování znalostí. Neinstalovat starou heartbeat službu:
   `sellbird run` je vyřazený no-op; podporovaným procesem je jen dashboard.

## Řízené nasazení

1. Zastavit všechny běžící R FLOW procesy a zajistit, že uživatelé během
   údržbového okna neotevřou dashboard ani nespustí CLI operace.
2. Znovu ověřit, že přednasazovací záloha existuje, je čitelná a její
   `integrity_check` vrací `ok`.
3. Spustit pouze dashboard:

   ```bash
   source .venv/bin/activate
   sellbird dashboard
   ```

   První dashboardový požadavek inicializující stav může migraci provést.
   Neprovádět paralelně druhou instalaci ani jiný zapisující proces.
4. Pokud migrace selže, zastavit dashboard a neprovádět opakované pokusy bez
   odstranění příčiny. Při rollbacku ověřit, že DB zůstala na v27; po úspěšném
   commitu ověřit verzi v29 a zkontrolovat idempotentní doplnění případných
   sloupců AI rozpočtu.
5. Po úspěchu read-only ověřit verzi, integritu, zachování dat a democi
   neprovenienčních legacy znalostí. Zaznamenat výsledek, neobsah zpráv ani
   kontaktní data.
6. Ověřit dashboardový status a ruční režim. Migrace sama není schválením
   znalostí ani aktivací pilotu.

## Obnova při problému

- Neexistuje bezpečná in-place down-migrace v29 → v27.
- Zastavit dashboard a všechny procesy, které mohou zapisovat.
- Zachovat aktuální DB jako samostatnou diagnostickou kopii; nepřepisovat ji.
- Obnovit pouze ověřenou v27 zálohu podle SQLite backup postupu v
  [docker dokumentaci](./docker.md#backups), ověřit integritu a počty řádků.
- Obnova v27 není povolením ke spuštění nezměněného kódu: nejprve opravit
  příčinu, zopakovat rehearsal na nové kopii a až potom plánovat další start.
- Nespouštět starší procesy nad nezávislými writable kopiemi stejného workspace.

## Co v tomto auditu nebylo provedeno

Nebyla spuštěna produkční migrace ani obnova, nebyla vytvořena trvalá druhá
databáze a nebyla změněna aktivní DB. Rehearsalové kopie byly dočasné a po
testu odstraněny.
