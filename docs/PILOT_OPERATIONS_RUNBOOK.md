# R FLOW — provozní runbook pro omezený e-mailový pilot

## Aktuálně: pilot neaktivovat

Verdikt auditu je **NOT READY**. Tento runbook popisuje budoucí ruční režim,
nikoli aktivovaný pilot.

- E-mailový Inbox/Outbox lze pilotovat až po migraci DB v29, lidském ověření
  potřebných znalostí, ověření schránky a provozním schválení odpovědné osoby.
- Poslední lokální konfigurace měla e-mail vypnutý, vyžadovala schválení a
  měla vypnuté automatické zpracování i odpovědi. Před pilotem ověřit
  efektivní konfiguraci na cílovém hostu; autopilot nesmí být zapnut.
- V auditu nebyly odeslány e-maily, spuštěna živá AI ani aktivován pilot.

## Povolený rozsah po splnění blokátorů

1. Jeden zákazník a pouze výslovně povolené kontakty.
2. První skutečné odeslání je právě jedna výslovně vybraná zpráva přes
   `sellbird outreach-pilot`; žádná automatická akviziční kampaň, hromadné
   odesílání ani follow-upy. Další limit musí operátor výslovně schválit až
   po kontrole výsledku tohoto prvního odeslání.
3. Každá odpověď zůstává v Outboxu ve stavu `pending_review`; operátor ji
   kontroluje a rozhoduje o ní jednotlivě.
4. Každý handoff má určeného člověka, vlastníka dalšího kroku a schválenou
   reakční dobu. Neznámé obchodní nebo technické požadavky eskalovat.
5. Dashboard a přehled Inbox/Outbox musí být dostupné po celou dobu, kdy se
   zpracovávají zprávy. Žádné automatické odesílání na pozadí.

Limit nastaví a schválí operátor před pilotem; tento dokument neurčuje počet,
protože pro něj nejsou podklady.

## Před otevřením pilotu

- [ ] Vytvořena ověřená v29 záloha a nasazení dokončeno podle
  [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md).
- [ ] `PRAGMA integrity_check` vrací `ok`; aktivní DB je v29. Citlivé počty
  nebo záznamy z databáze nepatří do veřejné dokumentace.
- [ ] Operátor schválil pouze ověřené znalosti podle
  [KNOWLEDGE_APPROVAL_CHECKLIST.md](./KNOWLEDGE_APPROVAL_CHECKLIST.md).
- [ ] Potvrzeny obchodní identita, odpovědnost za handoff a případně zveřejnění
  případové studie.
- [ ] SMTP i IMAP autentizace ověřeny pouze po schválení živého připojení;
  v posledním auditu nebyly kontaktovány. Skutečný příjem, synchronizace
  Inboxu a Outbox round-trip zůstávají neověřené.
- [ ] Odesílací oprávnění i e-mailová aktivace mají samostatnou doloženou
  evidenci; výchozí konfigurace zůstává `enabled=False` a `require_approval=True`.
- [ ] Pause All, Outbox send pause a postup vypnutí byly operátorem prakticky
  ověřeny v neprodukčním testu.
- [ ] Zapsán limit kontaktů, časové okno, povolené úkony a jméno služby
  odpovědné osoby v interním provozním záznamu, nikoli v tomto veřejném souboru.
Pokud některý bod chybí, pilot nezačínat.

## Handoff operátor a oprávnění příjemce

Konverzace `needs_human` zůstávají trvale uložené a jsou viditelné v dashboardu
v **Today** a **Conversations**. To je nyní jediný interní kanál upozornění.
Externí e-mailová ani jiná notifikace nemá nakonfigurovaného příjemce; panel
operátora to výslovně označuje jako **NOT CONFIGURED**. Než se začne spoléhat
na upozornění mimo dashboard, vlastník musí dodat jméno hlavního operátora,
ověřený a pravidelně kontrolovaný kanál a jeho cílovou adresu/účet. Tyto údaje
nevymýšlet ani nekopírovat do veřejné konfigurace.

Pro konkrétního příjemce otevřít jeho Outbox návrh a použít formulář
**Permission to contact**. Vyplnit pouze údaje podložené skutečným záznamem:
zdroj kontaktu, totožnost odesílatele, účel, konkrétní doložený právní titul,
důvod, typ kontaktu, důkaz, recenzenta, čas udělení a expiraci. Povinné jsou
také doklad GDPR základu a transparentních informací. Formulář odmítne
neúplné údaje; veřejná adresa sama nestačí. Detailní pravidla jsou v
[evidence oprávnění](./czech-outreach.md#recording-recipient-authorization-in-the-dashboard).
záznam oprávnění návrh neschválí ani neodešle. V režimu strict outreach
dashboard i CLI blokují schválení, dokud oprávnění a doručitelnost adresy
nejsou aktuálně ověřené; send gate kontroly opakuje před odesláním.

## Připravený postup ověření Pause All — nespouštět bez potvrzení

Tento postup nebyl proveden na produkční instanci. Před testem znovu
read-only ověřte, který dashboard a odesílací proces právě používáte; test
neprovádějte přes izolovaný Knowledge Review dashboard.

Nejdřív proveďte pouze read-only identifikaci cílového hostu, dashboardového
procesu, odesílacího procesu, efektivní konfigurace a cesty k DB každého
procesu. K porovnání použijte stejnou absolutní DB cestu a read-only SQLite
kontrolu; samotný dashboard port nebo lokální `data/sellbird.db` neprokazuje,
že jde o produkční databázi. Zaznamenejte původní hodnoty obou pause stavů,
aktivní procesy, počet čekajících položek a ověřenou zálohu. Pokud se DB
cesty neshodují nebo proces nelze jednoznačně určit, test zastavit.

Než se změní produkční stav, je nutné výslovné potvrzení vlastníka pro přesný
host a konkrétní testovací okno. Samotné potvrzení této přípravy změnu
nepovoluje. Předem musí být připravena obnova původního bezpečného stavu a
ověřena záloha. Praktický test musí používat pouze izolovanou DB a fake
transport: připravit falešný schválený e-mail, zapnout Pause All a send
kill switch, ověřit, že pokus o dispatch nevyvolá transport, restartovat
proces, znovu načíst oba pause stavy a zopakovat blokovaný dispatch. Závěrem
ověřit nedotčenou DB a historii, ponechat odesílání vypnuté a zdokumentovat
výsledek. Nikdy pro test nepoužít zákaznický kontakt ani skutečný SMTP
transport.

## Ruční denní postup

1. Spustit podporovaný proces:

   ```bash
   source .venv/bin/activate
   sellbird dashboard
   ```

   `sellbird run` je vyřazený no-op; nepoužívat ho jako službu. Inbox sync
   a operátorské kroky jsou on-demand, ne heartbeat automat.

2. Před synchronizací zkontrolovat dashboard:
   - `/api/system/status`: DB čitelná, poslední sync, send pause a Outbox;
   - `/api/operator/status`: `manual_review`, Pause All a automatizace;
   - `/api/today`: čekající handoffy a návrhy.
3. Synchronizovat Inbox pouze ručně. Neznámou identitu neodhadovat; nepropojenou
   zprávu ponechat v Inboxu k lidskému posouzení.
4. Analýzu spustit jen pro zprávy v dohodnutém rozsahu a jen s dostupnými,
   schválenými znalostmi. Pokud znalost chybí, předat člověku.
5. U každého návrhu otevřít zdroje a ověřit fakta, cenu, kreditové podmínky,
   slíbené funkce, odkazy, příjemce a celý kontext konverzace.
6. Návrh buď jednotlivě schválit, nebo odmítnout. Nepoužívat bulk approve.
   Nic se nesmí odeslat, pokud není v Outboxu schváleno oprávněným operátorem
   a znovu povoleno send gate.
7. Po další zprávě zkontrolovat konverzaci, stop-on-reply a handoff. Neodesílat
   ručně kopii zprávy, která mohla být odeslána při nejasném výsledku.
8. Na konci dne zkontrolovat Inbox, pending/approved/failed/cancelled Outbox,
   konverzace `needs_human`, synchronizace a aktivitu. Zapsat jen agregované
   provozní počty do schváleného interního systému.

### První skutečný e-mail

Po splnění všech bran použijte pouze stávající guarded SMTP workflow
([podrobný postup](./czech-outreach.md#single-message-pilot)). `prepare`
vytváří jeden návrh a nic neposílá; `preview` ověří konkrétní obsah a blokace.
Příprava může kontakt předat nakonfigurovanému verifieru; schvalte předem jeho
náklady, zpracování údajů a podmínky použití.
Odeslání vyžaduje samostatnou aktivaci s doloženou evidencí, ruční schválení
stejného Outbox ID a shodu preview digestu. Použijte `outreach-pilot send`,
který zpracuje pouze toto ID; nespouštějte obecné odčerpání Outbox fronty.
Po prvním e-mailu zastavte další schvalování a zkontrolujte výsledek. Při
nejasném SMTP stavu zprávu nikdy neposílejte znovu.

## Co sledovat

| Oblast | Kontrola | Očekávaná reakce |
|---|---|---|
| Nové/příchozí zprávy | Inbox counts a historie sync | Nejasná identita zůstává bez automatického přiřazení. |
| Zpracování | `/api/today`, detail Inboxu, `actions` | Chyba AI znamená prázdný návrh/handoff, ne improvizovanou odpověď. |
| Návrhy | `/api/outbox` | Každá odpověď čeká na lidské schválení. |
| Handoff | `/api/conversations`, `/api/activity` | Potvrdit vlastníka dalšího kroku; nikdy netvrdit, že člověk už kontaktoval zákazníka bez důkazu. |
| Odeslání | Send pause, approved/sending/sent/failed | Při nejistém výsledku nic neposílat znovu; nejdřív ověřit provider a Outbox. |
| Rozpočet AI | `/api/usage` a `/api/ai/cost/overview` | Neznámá cena, limit nebo aktivace znamená zastavit AI volání. |
| Měřené operace | `/api/usage` → `operations` | Discovery provider queries, HTTP požadavky profilování, Inbox sync a stavy Outboxu jsou počítány odděleně; cena e-mailového providera není dostupná a zůstává `null`. |
| Nevyřízená AI rezervace | `/api/usage` a `ai_budget_reservations` | Rezervace bez výsledku se po restartu účtuje celým odhadem; před dalším spuštěním ji člověk prověří, neuvolňovat ji automaticky. |
| Doručitelnost | `/api/operator/status` → `delivery_feedback` | Kontrolovat 30denní hard/soft/unknown bounce rate; provider complaint feed není dostupný a nesmí se považovat za nulu. |
| Komunikační politika | `/api/operator/status` → `policy_revision` a `Pause All` | Změny mají revizní otisk v auditním logu. Pro konkrétní firmu nebo kontakt použít `/api/operator/scope-pause`; důvod pauzy je povinný. |
| Prioritizace firem | Companies → `fit_explanation` | Oddělit vhodnost firmy, kvalitu kontaktu, nákupní příležitost a engagement. Neověřená nebo chybějící fakta jsou `unknown`, nikoli negativní důkaz. |
| Integrace | Inbox sync status a provider connection status | Selhání považovat za blokující; neobcházet ho jiným providerem. |
| Proces a DB | Interní `/healthz` kontrola Dockeru | Úspěch potvrzuje pouze dostupnost procesu a databázový dotaz; neověřuje SMTP, IMAP, Telegram ani externí plánovač. |
| Auditní stopa | `/api/activity` (posledních 100) | Před rozšířením ověřit retenci/export; dashboard není alerting. |

`policy_revision` je deterministický otisk nastavených oprávnění, nikoli náhrada
za kontrolu auditních záznamů. Scopované pauzy blokují získání automatizačního
nároku i finální odeslání; jejich zrušení vyžaduje samostatnou akci operátora.
Skóre firmy zůstává vysvětlitelné a v `actions` se ukládá jen při změně jeho
obsahu, včetně odkazů na použité profily a záznamy.

## Okamžité pozastavení

Pozastavit pilot při jakékoli chybě faktů, duplicitním odeslání, nedodrženém
opt-outu, nečekaném automatickém odeslání, poškozené DB, selhání provideru,
nejasném Outbox stavu, ztraceném handoffu nebo nedostupnosti odpovědného člověka.

1. V dashboardu zapnout **Pause All**.
2. V Outboxu aktivovat globální **Sending pause/kill switch**.
3. Zastavit dashboardový proces a případné další lokální R FLOW procesy.
4. Pokud by pilot používal externě spravovaný provider/kampaň, pozastavit ji
   také přímo u providera.
5. Zachovat DB a logy; nemažte ani neobnovujte je bez ověřené zálohy.
6. Před obnovením určit příčinu, zkontrolovat Inbox/Outbox a získat lidské
   schválení.

## Ukončení pilotu

Vypnout automatizace, zapnout Pause All a send kill switch, zastavit proces,
zkontrolovat a uzavřít čekající návrhy/handoffy, zpracovat opt-outy a vytvořit
ověřenou zálohu. Neodstraňovat historii ani potlačení adres. Rozšíření na
další zákazníky vyžaduje nové posouzení kapacity, telemetrie, znalostí a
provozních odpovědností.
