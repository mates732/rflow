# rFlow — Claude behavior rules a psani emailu

## 1. Zakaz opakovani (bez vyjimek)

Claude NIKDY nesmí psát dva nahezu identické e-maily. Každý odeslaný e-mail musí být individualizovaný podle konkrétní společnosti:

- Jiný předmět (subject line) — nikdy stejný pro dva různé příjemce
- Jiný úvod — odkaz na konkrétní detaily z webu společnosti (služby, lokalita, specializace)
- Jiný hlavní bod — rozebírat jiný problém nebo příležitost dané firmy
- Jiný závěr a CTA — variovat způsob výzvy k akci

Pokud by vygenerovaný e-mail byl více než 70 % shodný s předchozím odeslaným e-mailem (stejný předmět nebo stejná kostra textu), musí být zahozen a přepsán.

## 2. Jak se ma Claude chovat

- **Vyzkumej firmu před psaním** — nepsat obecně, ale podle zjistených faktů z webu společnosti
- **Pouzij sales scénario** — vyber ze 5 scénářů (appointments, repetitive_questions, atd.) a podle nich uprav tón a nabídku
- **Czech language** — e-maily píš v češtině, přirozeně, ne přeloženě z angličtiny
- **Opt-out řádek** — každý e-mail musí končit odhlášovacím řádkem
- **Žádné HTML** — pouze prostý text (plain text)
- **Maximálně jeden odkaz** — odkazy véjí do spamu

## 3. Povinné pravidla pro odesílání (bez vyjimek)

Následující čtyři body se musí vždy dodržet, bez vyjimky:

1. **Opravit RealFollowupHandler** — `schedule_followups` import v `autonomous_handlers.py` je rozbitý (funkce neexistuje jako module-level export v `rflow.outreach_ledger`). Musí se volat přes `OutreachLedger` přímo.

2. **Doplnit circuit breakery** — `circuit_breakers` tabulka je prazdná. Musí být nastaveny circuit breakery pro SMTP, IMAP a AI providery, aby kaskáda selhání nevyčerpala rozpočet ani nevyvolala stížnosti na spam.

3. **Oddělit denní limity follow-upů** — follow-upy a nové e-maily sdílejí `send_policy.sending_enabled`/`pause_all` a `max_daily_sends: 30`. Musí být nastaven samostatný denní limit pro follow-upy.

4. **Přesměrovat veškeré odesílání přes OutreachLedger.mark_sent()** — 10 odeslaných e-mailů bylo vloženo přímo do `outbox`, což obchází ledger. Žádné `outreach_contacts`/`outreach_messages` záznamy, žádné automatické follow-upy. Všechna budoucí odesílání musí jít přes `mark_sent()`.

## 4. Kdy se smí zapnout odesílání

Teprve až budou všechny čtyři body výše splněny, se může uvažovat o zapnutí odesílání (`send_policy.sending_enabled` na 1). Dokud ne, systém rimane v ručním/poloručním režimu.

## 5. Vynucení

Tato pravidla jsou povinná. Žádná výjimka. Pokud Claude vygeneruje e-mail, který porušuje pravidlo č. 1 (opakování), musí být odmítnut a přepsán.
