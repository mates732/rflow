# R FLOW — checklist prvního kontrolovaného pilotu

## Verdikt nyní: NOT READY

Pilot nebyl aktivován. Tento checklist nic neschvaluje a není povolením
k migraci, e-mailu, placené AI ani automatizaci. Rozhodovací evidence je v
[FINAL_PRELAUNCH_AUDIT.md](./FINAL_PRELAUNCH_AUDIT.md).

## Doporučený rozsah

Začněte s **jednou ručně ověřenou firmou, jedním kontaktem a jedním
počátečním e-mailem**, který člověk zkontroluje a jednotlivě schválí. Určete
jednoho lidského operátora. První pilot nemá obsahovat hromadné oslovení,
autonomní akvizici, automatickou odpověď ani follow-up. Rozšíření povolte až
po ručním vyhodnocení prvního průchodu a novém souhlasu odpovědné osoby.

## A. Lidská a obchodní příprava

- [ ] Odpovědná osoba schválila pilot a jeho konkrétní rozsah.
- [ ] Určen vlastník provozu, vlastník obchodního handoffu a zastupující osoba.
- [ ] Potvrzena identita odesílatele; produktová tvrzení vycházejí z
  uživatelem schváleného `docs/SOURCE_OF_TRUTH.md` a respektují jeho
  výslovné výhrady.
- [ ] Ceny, kredit, smluvní/platební podmínky, slevy a dostupnost dema jsou
  ověřeny člověkem; pokud nejsou, nic z toho neslibovat a předat dotaz.
- [ ] `docs/SOURCE_OF_TRUTH.md` používá přesnou uživatelem schválenou revizi;
  nepožadovat jeho opětovné schválení ani neměnit jeho obsah.
- [ ] Každý použitý DB výňatek z `skills/communication_knowledge.local.md`
  byl samostatně lidsky ověřen, schválen a je aktuální. Import ho automaticky
  neschvaluje.
- [ ] `skills/product_knowledge.md` a ostatní neověřené zdroje zůstávají
  mimo zákaznické prompty; nepoužívat je k doplnění nebo přepsání Source of
  Truth. Writer i personalizované preview čerpají produktová fakta pouze z
  připnutého Source of Truth; konfigurace ani historické Scout poznámky nejsou
  schváleným důkazem. Bez platného Source of Truth se draft nevytvoří.
- [ ] Odstraněné soubory v `docs/knowledge_candidates/` nebyly obnoveny.
- [ ] Pro každý kontakt doložena oprávněnost oslovení a zvolená právní cesta;
  veřejná adresa ani ověřená doručitelnost právní titul nenahrazují.
- [ ] Právník potvrdil použitelný titul pro konkrétní zemi, typ příjemce a
  zdroj kontaktu, včetně informační povinnosti a podmínek obchodního sdělení.
- [ ] Vlastník schválil retenční lhůty, proces pro žádost o přístup/výmaz,
  pravidla záloh a zachování minimální suppression evidence. Aktuální
  implementace neposkytuje doložený retenční plán ani výmazový endpoint.
- [ ] Schválen přesný obsah prvního e-mailu, příjemce, čas a limit.
- [ ] Určen interní kanál a očekávaná reakční doba pro handoff.

## B. Technická připravenost

- [ ] Cílový host a efektivní konfigurace byly ověřeny bez zobrazení secretů.
- [ ] Produkční DB verze byla zjištěna read-only. Aktuální lokální snapshot
  `data/sellbird.db` je v27 (`integrity_check=ok`, 34 aplikačních tabulek;
  35 včetně SQLite `sqlite_sequence`), ale není
  potvrzeno, že odpovídá produkčnímu cíli; kód obsahuje migrace do v29.
- [x] Rehearsal lokálního v27 snapshotu na dočasných kopiích prošel: v29,
  integrity `ok`, počty řádků stávajících tabulek zachované, opakované
  `init_db()` idempotentní, restore kopie v27 a integrity `ok`. Kopie byly
  odstraněny; toto neověřuje cílovou DB.
- [ ] Výslovné povolení pro případnou produkční migraci je zaznamenáno.
- [ ] Záloha cílové DB je uložena v zabezpečené nové cestě a obnova ověřena
  na cílovém prostředí. Produkční záloha nebyla vytvořena.
- [ ] Žádná zastaralá `sellbird-daily.service` není instalována; `sellbird run`
  je no-op a R FLOW nemá background heartbeat.
- [x] Historicky proběhla SMTP autentizace přes Zoho TLS/465, IMAP
  autentizace po zapnutí IMAP, synchronizace 4 zpráv, jejich uložení do
  SQLite a ověření Inbox API. Platí pro tehdejší test/config.
- [ ] Skutečné SMTP odeslání, doručení do druhé vlastní schránky, odpověď
  stažená přes IMAP a její přiřazení/zpracování v R FLOW ještě nejsou
  ověřeny. Nový login není nutný bez konfigurace/credential změny nebo
  konkrétního selhání; odeslání vyžaduje samostatné oprávnění a úplný náhled.
- [x] Handoff/Inbox/Outbox prošly izolovanými testy s fake providerem;
  tyto testy nedokládají živé odeslání, doručení ani round-trip.
- [x] Izolované handoff testy pokrývají pozitivní zájem, schůzku, cenu,
  stížnost, přijatou i zmíněnou-nepřijatou přílohu; neznámá klasifikace se
  předává člověku a handoff zůstává v DB po restartu.
- [ ] Pause All a send kill switch byly prakticky ověřeny na cílovém
  neprodukčním prostředí.
- [ ] AI budget a provider jsou schválené; živé/placené AI se nepoužije bez
  výslovného souhlasu.
- [ ] E-mail je v režimu lidského schválení; auto-processing, auto-reply,
  autopilot a follow-up zůstávají vypnuté.
- [ ] Lokální dashboard a postup zastavení jsou pro operátora dostupné.
- [ ] Je určen operátor, který dashboard aktivně kontroluje; externí alerting
  a automatické handoff notifikace nejsou implementovány.
- [ ] Retenční a výmazový proces byl právně i provozně schválen.

## C. První ruční průchod

- [ ] Discovery odhad nákladů zkontrolován; žádný placený provider bez
  souhlasu.
- [ ] Jedna firma ručně potvrzena proti veřejným důkazům.
- [ ] Kontakt, ověření adresy, právní titul a suppression zkontrolovány.
- [ ] Personalizovaný preview citován pouze z ověřených firemních faktů.
- [ ] Outbox položka zůstala `pending_review` až do lidského schválení.
- [ ] Před odesláním znovu prošly recipient, duplicate, permission, daily cap,
  quiet/send window, opt-out, Pause All a kill switch gates.
- [ ] Operátor po odeslání ověřil Sent stav. Při nejasném výsledku se e-mail
  neopakuje, dokud člověk neověří provider.
- [ ] Příchozí odpověď byla spárována do správného vlákna a zastavila další
  follow-upy.
- [ ] AI nepodložené, cenové, právní, smluvní, technické nebo citlivé dotazy
  předala člověku; Outbox nic neposlal automaticky.
- [ ] Handoff obsahuje celou relevantní historii, shrnutí a další krok.
- [x] Izolované testy ověřují persistentní handoff pro pozitivní zájem a
  požadavek schůzky, jeho prioritu a zobrazení i pro starší nevyřešenou
  konverzaci. Testy nedokládají skutečné převzetí operátorem, jeho identitu
  ani doručení notifikace.
- [ ] Určený operátor skutečně převzal handoff, zkontroloval kontext a
  potvrdil navazující postup.
- [ ] Po jediném kontaktu pilot pozastaven a výsledek ručně vyhodnocen.

## D. Follow-up — vypnuto

- [ ] Follow-upy zůstávají vypnuté pro první pilot.
- [ ] Pozdější povolení vyžaduje samostatné lidské rozhodnutí a cílovou
  verifikaci.
- [ ] Povolená reviewed cesta smí vytvořit nejvýše jeden follow-up po čtyřech
  českých pracovních dnech bez odpovědi; po odpovědi, odmítnutí nebo
  suppression nebo ručním zastavení kontaktu se nesmí schválit ani odeslat.
  Izolované regresní testy pokrývají zastavené stavy a suppression.
- [ ] Nepoužívat legacy 3-email sequence s kalendářními prodlevami jako
  náhradu za schválenou single-follow-up cestu.

## Go / No-Go

**GO** lze rozhodnout pouze po odškrtnutí všech bodů A–C, použití schváleného
Source of Truth bez přepisování jeho výhrad, schválení konkrétního obsahu a
kontaktu a samostatném rozhodnutí odpovědné osoby. Zelené unit testy nejsou
samy o sobě souhlasem.

**Nyní: NO-GO.** Source of Truth je schválen a runtime jej používá; lokální
migrační rehearsal prošel, ale cílová DB/config nejsou ověřeny. SMTP/IMAP
autentizace a synchronizace 4 zpráv jsou historicky ověřené; skutečné
odeslání, doručení, odpověď na kontrolovanou zprávu a její kompletní
zpracování neproběhly/doloženy nejsou. Právní titul konkrétního kontaktu a
retenční proces nejsou potvrzeny a handoff operátorem nebyl skutečně převzat.
Žádný pilot nebyl spuštěn.

Poslední zaznamenaná bezpečná kompletní sada
`.venv/bin/pytest -q -m 'not real_claude_cli'` prošla: 4,437 passed,
23 skipped, 3 deselected, 19,039 warnings. V tomto pokračování cílená sada
`.venv/bin/python -m pytest -q tests/test_zoho_mail.py tests/test_outbox_native.py tests/test_sales_workflow_e2e.py tests/test_sales_handoff.py tests/test_handoff.py tests/test_dashboard_conversations.py tests/test_do_not_contact.py tests/test_reviewed_sending.py tests/test_compliance_footer.py`
prošla: 592 passed, 0 failed. Testy tohoto běhu nepoužily skutečnou schránku,
kontakt ani produkční databázi.
