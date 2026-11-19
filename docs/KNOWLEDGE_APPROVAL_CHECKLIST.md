# Kontrolní seznam schválení znalostí

## Stav

- **Importer nic automaticky neschvaluje.** `docs/SOURCE_OF_TRUTH.md` má ve
  frontmatteru `pending_human_review` / `unverified`; jeho relevantní odstavce
  se mohou pouze stageovat jako kandidáti čekající na kontrolu.
- Deset dokumentů v `docs/knowledge_candidates/` bylo odstraněno na výslovný
  pokyn provozovatele; nejsou aktivní ani importovatelné.
- `skills/product_knowledge.md` zůstává zachován, ale `Brain.load_skill()`
  jej fail-closed odmítá načíst do agentních promptů. Stejně je blokován
  `skills/competitive_intel.md`; jejich obsah není schválenou znalostí.
- `skills/communication_knowledge.local.md` zůstává povoleným lokálním
  operátorským zdrojem. `docs/SOURCE_OF_TRUTH.md` lze také importovat, ale
  pouze jako kandidátní výňatky. Oba zdroje vytvářejí `pending` / `unverified`;
  stav každé položky a její zdroj je nutné ověřit před schválením.
- Zdrojový dokument současně tvrdí, že není na importním allowlistu, zatímco
  runtime jej na allowlistu má. Tento rozpor zde zůstává výslovně otevřený.
  Návrh k samostatnému schválení vlastníkem: opravit pouze odpovídající
  větu/frontmatter v `docs/SOURCE_OF_TRUTH.md`, aby popisovala kandidátní
  import bez automatického schválení. Do té doby se řídí skutečným runtime
  allowlistem; tento dokument ani jeho obsah se v rámci review neupravuje.
- `docs/SOURCE_OF_TRUTH.md` není sám o sobě schválený zákaznický podklad.
  Relevantní výňatky lze uložit jako `pending` / `unverified`; každý záznam
  vyžaduje samostatné lidské ověření a schválení. Runtime nikdy nenačítá
  kandidátní odstavce přímo ze souboru.
- Schválení jednotlivého výňatku neproměňuje jeho podmíněná, neúplná nebo
  výslovně nepotvrzená tvrzení ve fakta. Agent musí zachovat tyto výhrady a
  při nedostatečné odpovědi předat případ člověku.
- Před pilotem ověřit soukromě stav runtime znalostí na cílovém hostu.

## Povinná kontrola každého DB výňatku před jeho schválením

Před schválením ověřit:

- [ ] Tvrzení je doložené autoritativním zdrojem, nikoli jen jazykovým
  předpokladem nebo návrhem textu.
- [ ] Zdroj, soubor a sekce odpovídají výňatku; obsah se nezměnil od ingestu.
- [ ] Tvrzení je aktuální a bezpečné pro sdělení zákazníkovi.
- [ ] Rozlišuje ověřenou dostupnost, vývoj, plán a individuální posouzení.
- [ ] Neobsahuje osobní údaje, tajemství, nepovolený případový údaj ani
  nepotvrzený obchodní závazek.
- [ ] Kategorie a `source_ref` jsou smysluplné; nejde o pouhý obecný štítek.
- [ ] Schválení/odmítnutí provedl oprávněný člověk pro právě tuto položku.

Schvalovat jen ověřené položky; nevybírat „schválit vše“. Při nejistotě
odmítnout nebo ponechat pending. Změna zdrojového souboru zneplatní výňatky
z tohoto souboru, protože se kontroluje hash celého zdroje.

## Implementační záruky a jejich hranice

- Allowlist, kontrola cest/symlinků, hash zdroje, citlivostní filtr a stabilní
  identifikátory omezují import.
- `stage_knowledge_entry()` zapisuje výhradně pending/unverified.
- `save_knowledge_entry()` nyní také vždy zapisuje pending/unverified a nemá
  parametr pro přímé schválení.
- Dashboardové review endpointy jsou autentizované a pracují po jedné položce.
  Nabízejí `APPROVE`, `REJECT`, `NEEDS_REVISION` a `KEEP_PENDING`; každé
  rozhodnutí vyžaduje zaznamenané jméno recenzenta, čas, poznámku, hash obsahu,
  úplný snapshot posuzované verze a provenance zdroje. Approve navíc vyžaduje
  explicitní potvrzení kontroly všech tvrzení a kontrolu aktuálního hashe
  souborového zdroje. Jméno recenzenta je místní, uživatelem zadaný údaj,
  nikoli samostatně ověřená identita.
- Úprava položky zachová předchozí verzi v append-only historii a vrátí
  aktuální záznam do `pending / unverified`. Historické schválení tedy
  nepovoluje novou verzi. Změněný, chybějící nebo nepovolený souborový zdroj
  zneplatní použití starého schválení; loader dál ověřuje hash při každém
  načtení.
- `current_approved_knowledge()` filtruje neschválené, neověřené a zastaralé
  DB záznamy. Společný loader načítá pouze jednotlivé záznamy z databáze;
  výňatek ze `SOURCE_OF_TRUTH.md` se stane použitelným až po samostatném
  schválení a při změně zdroje přestane být aktuální. Při absenci relevantní
  znalosti se zákaznický draft nevytvoří a konverzace se ponechá člověku.
- `Brain.load_skill()` blokuje `product_knowledge.md` a
  `competitive_intel.md`; `communication_previews` používá pouze schválené
  znalostní výňatky a raw lokální staging soubor do modelového promptu
  nevkládá. Schválený výňatek ze Source of Truth nezískává automaticky
  přednost před jiným schváleným zdrojem; případný rozpor vyžaduje lidské
  vyřešení.
- Oprávněný lokální proces s přímým zápisem do SQLite může změnit DB mimo
  dashboard. Přístup k workspace a databázi proto považovat za privilegovaný;
  nejde o ochranu před administrátorem místního stroje.

Schválení DB výňatků evidovat přes dashboard a kontrolovat jejich zdroj i
stav. Runtime gate brání použití neověřených skills a DB výňatků; stav
znalostí v cílové/produkční DB ani souhlas s aktivací AI tím nejsou ověřeny.
Ani `SOURCE_OF_TRUTH.md` není výjimkou ze schvalování jednotlivých položek.

## Schéma review historie a bezpečný rollout

Migrace v30 přidává tabulku `knowledge_review_history` bez cizího klíče na
aktuální záznam, aby smazání položky nesmazalo auditní historii. Ukládá
rozhodnutí, recenzenta, čas, poznámku, přesný obsah včetně jeho SHA-256,
kategorii a zdrojové reference/cestu/sekci/hash. Samotné doplnění migrace do
kódu neprovádí migraci žádné databáze; běžné `StateManager.init_db()` ji
provede až při startu aplikace. Existující review řádky se při migraci uloží
jako `legacy_snapshot` s jejich zaznamenaným recenzentem, časem a současnou
verzí obsahu; starší historii před v30 nelze zpětně rekonstruovat.

Před nasazením na aktivní databázi je proto nutný samostatně schválený rollout:

1. Zastavit procesy Sellbird a pořídit ověřenou zálohu SQLite včetně WAL.
2. Obnovit zálohu do dočasné kopie a v ní ověřit v30, integritu a historii
   všech čtyř rozhodnutí, úprav a zastaralého zdroje.
3. Zkontrolovat, že produkční konfigurace i automatické odpovídání zůstávají
   vypnuté a že loader nepoužívá žádnou neaktuální položku.
4. Teprve po výslovném souhlasu provozovatele spustit aplikaci proti aktivní
   databázi; do té doby ji neotevírat přes dashboard ani jiný kód, který volá
   `init_db()`.

V rámci tohoto review byla změna otestována jen na dočasných SQLite DB;
aktivní databáze ani její `user_version` nebyly otevřeny ani migrovány.
