# R FLOW — kontrolní seznam pro řízené spuštění

Datum cílového spuštění: **18. 11. 2026**

## Aktuální rozhodnutí: NEZAHÁJIT outbound

Readiness verdict je **NOT READY**. Tento checklist připravuje bezpečný postup;
není souhlasem s produkční migrací ani s odesíláním skutečných zpráv.
Neposílejte nic potenciálním zákazníkům, dokud odpovědná osoba neuzavře
blokátory a vlastník projektu výslovně neschválí první outbound.

R FLOW je v tomto scope platforma pro akvizici a e-mailovou komunikaci.
Operace se spouštějí ručně; nepovolujte unattended autopilot.

## Aktuálně ověřený stav

- [x] Aktivní SQLite byla otevřena read-only: schema v27,
  `PRAGMA integrity_check = ok`.
- [x] Efektivní lokální konfigurace má e-mail vypnutý, `require_approval=True`,
  follow-upy vypnuté a denní workflow vypnuté.
- [ ] SMTP/IMAP autentizace nebyla v posledním ověření provedena. Žádná zpráva
  nebyla odeslána; provider round-trip zůstává neověřený.
- [x] Produkční databáze, outbound ani autopilot nebyly aktivovány.
- [ ] DB v27 nebyla migrována a nebyla vytvořena nová trvalá produkční záloha.
- [ ] SMTP/IMAP příjem, Inbox sync, přiřazení threadu a bezpečně schválené
  odeslání nebyly ověřeny jako end-to-end.
- [ ] Kandidáti čekají na lidskou kontrolu; stav runtime znalostí ověřit
  soukromě na cílovém hostu před pilotem.
- [ ] Ověření Claude CLI přihlášení / živého modelového volání nebylo provedeno.
- [ ] Praktické ověření Pause All, send kill switch a operátorských notifikací
  v nasazení nebylo provedeno.

## Povinné brány před spuštěním

Každý bod musí být potvrzen člověkem. Neznámý stav znamená **STOP**.

### 1. Obchodní a compliance schválení

- [ ] Potvrdit přesnou nabídku, odesílatele, podpis a webové odkazy.
- [ ] Potvrdit jurisdikce, povolené recipienty, právní základ a povinné
  identifikační/unsubscribe údaje. Neodhadovat právní soulad.
- [ ] Zkontrolovat suppression/unsubscribe seznam a vyloučit nesouhlasící,
  neověřené či jinak zakázané kontakty.
- [ ] Schválit znalosti, které se smějí použít v zákaznickém textu. Každý
  kandidát musí zůstat `pending/unverified`, dokud jej oprávněný člověk
  nezkontroluje a jednotlivě neschválí.
- [ ] Určit vlastníka příchozích odpovědí, handoff notifikaci, reakční dobu
  a zastupující osobu.

### 2. Databáze a recovery

- [ ] Určit údržbové okno a člověka odpovědného za obnovu.
- [ ] Zajistit schválenou, chráněnou cestu pro zálohu; DB může obsahovat osobní
  údaje. Nevytvářet kopii na běžném sdíleném místě.
- [ ] Před jakýmkoli zapisujícím spuštěním vytvořit zálohu na novou cestu:

  ```bash
  source .venv/bin/activate
  sellbird backup --to /absolute/secure/path/rflow-before-launch-UNIQUE.db
  ```

- [ ] Ověřit integritu zálohy, provést obnovu/rehearsal na oddělené pracovní
  kopii a porovnat zachování dat. Citlivé počty zůstanou v interním záznamu.
- [ ] Migraci v27→v29 provést pouze po explicitním schválení údržbového okna
  podle [PRODUCTION_DEPLOYMENT_PLAN.md](./PRODUCTION_DEPLOYMENT_PLAN.md).
  Migrace může proběhnout při inicializaci DB; samotné otevření dashboardu
  během údržby může být zapisující operací.
- [ ] Po migraci ověřit verzi, integritu, počty řádků a dashboard status.

### 3. E-mail a odesílací oprávnění

- [ ] Connection-only SMTP/IMAP test nebyl v posledním ověření proveden:

  ```bash
  sellbird smtp test
  ```

- [ ] Vlastník schránky ověří sender identity a doménovou autentizaci (SPF,
  DKIM, DMARC) u poskytovatele/doménového správce.
- [ ] S výslovným souhlasem provést nejprve inbound test a následně jeden
  ručně schválený outbound test pouze na vlastní testovací mailbox.
- [ ] Ověřit Inbox synchronizaci, správné přiřazení zprávy, thread history,
  deduplikaci, unsubscribe, Outbox status a provider error handling.
- [ ] Prakticky ověřit Pause All a globální send kill switch; potvrdit, že
  po restartu zůstává approval režim aktivní.
- [ ] Zachovat `require_approval=True`, `sending_mode=approval_queue`,
  follow-upy vypnuté. Neaktivovat autopilot ani bulk approve.
- [ ] E-mail je nyní vypnutý. Ponechat jej vypnutý, dokud nebude zvlášť
  zdokumentována právní/e-mailová evidence a schválena přesná konfigurace.
- [ ] První skutečný test omezit na **jednu** výslovně vybranou zprávu přes
  `sellbird outreach-pilot`, nikdy přes hromadné vypouštění fronty. Další
  zprávy povolit až po kontrole výsledku a novém souhlasu.

### 4. AI, konverzace a náklady

- [ ] Ověřit lokální přihlášení poskytovatele a že aktuální model odpovídá
  schválené konfiguraci; bez schválení neprovádět placené/live volání.
- [ ] Nastavit a nezávisle zkontrolovat AI rozpočet, ceny modelů a kill switch.
  Neznámá cena, limit nebo aktivace musí AI volání zablokovat.
- [ ] Ověřit, že model obdrží pouze aktuální schválené znalosti a relevantní
  kontext. Bez relevantní znalosti musí systém předat zprávu člověku.
- [ ] Zkontrolovat české vykání, fakta o produktu, cenu, odkazy a sender identity
  u každého návrhu před schválením.
- [ ] Ověřit handoff pro zájem, cenu/slevu, demo, člověka, stížnost a složitý
  požadavek; brief musí obsahovat historii, důvod, potřeby a další krok.
- [ ] Potvrdit, že po handoffu AI nepokračuje v jednání ani neslibuje neověřené
  podmínky.

## Postup prvního dne po schválení všech bran

1. Operátor zaznamená schválený rozsah, limit kontaktů, časové okno a
   odpovědnost. Pokud chybí jediný bod výše, spuštění se odloží.
2. Aktivuje venv a spustí pouze dashboard:

   ```bash
   source .venv/bin/activate
   sellbird dashboard
   ```

3. Zkontroluje system/operator status, DB integrity, send pause, schvalovací
   režim, čekající Outbox, Inbox sync a dostupnost operátora.
4. Spustí pouze schválenou akvizici; před placeným providerem nejprve zkontroluje
   odhad nákladů. Každého kandidáta ručně prověří, ověří zdroj/fakta a
   suppression/eligibility.
5. Pro první zprávu použije pouze jednorázový guarded pilot:

   ```bash
   sellbird outreach-pilot prepare --company-id COMPANY_ID \
     --email RECIPIENT_ADDRESS --run-id DISCOVERY_RUN_ID
   sellbird outreach-pilot preview --outbox-id OUTBOX_ID
   ```

   Příprava vytvoří nejvýše jeden návrh a neodesílá. Operátor ověří úplný
   soukromý náhled, zdroje, souhlas/povolení, suppression stav i blokace.
   Před odesíláním musí být samostatně splněna `outreach-activate` evidence a
   schválena aktivace e-mailu; poté se schválí pouze tento konkrétní Outbox
   záznam. Žádné hromadné approve.

6. Je-li stále povolené odeslání, použije přesný preview digest a stejné ID
   návrhu jako potvrzení:

   ```bash
   sellbird outreach-pilot send --outbox-id OUTBOX_ID \
     --review-sha256 REVIEW_DIGEST --confirm-outbox-id OUTBOX_ID
   ```

   Tento příkaz je omezen na jednu položku. Po výsledku odesílání znovu
   pozastaví a vyhodnotí provider status; SMTP přijetí samo o sobě nepotvrzuje
   doručení. Nejasný výsledek nikdy neopakuje ručně ani příkazem.
7. Průběžně kontroluje příchozí zprávy, thread match, klasifikaci a handoffy.
   Závažný zájem nebo citlivý požadavek převezme pojmenovaný člověk.
8. Po první zprávě zastaví další schvalování, ověří provider status,
   duplicity, odpovědi a náklady; pokračovat může až po nové lidské kontrole.
9. Na konci dne zkontroluje Inbox, Outbox, open/needs-human conversations,
   suppression, activity a usage. Zaznamená agregované počty, ne osobní obsah.

## Okamžitá podmínka STOP

Zapnout Pause All a send kill switch a zastavit další schvalování při nečekaném
odeslání, chybném příjemci, duplicitě, unsubscribe/suppression selhání,
neověřeném tvrzení, ztraceném threadu/handoffu, nejasném send statusu,
provider/AI chybě, rozpočtové nejistotě nebo poškození DB. Obnovit provoz lze
teprve po určení příčiny a schválení odpovědnou osobou.

## Finální autorizace

Checklist nepovoluje skutečný outbound. První zákaznické odeslání vyžaduje
samostatné výslovné schválení vlastníka projektu po uzavření všech kritických
bodů. Žádné automatické kampaně ani autopilot.
