# R FLOW — report úklidu znalostní báze

Datum: **2026-11-17**

## Odstraněno

Na výslovný pokyn bylo odstraněno všech deset souborů z
`docs/knowledge_candidates/`:

- `company_overview.md`
- `product_virtual_reception.md`
- `pricing_and_custom_quotes.md`
- `sales_arguments.md`
- `objection_handling.md`
- `communication_style.md`
- `sales_handoff_rules.md`
- `telephony_sim_integration.md`
- `case_study_anonymized_wellness.md`
- `development_roadmap.md`

Kontrola souborů potvrdila, že v této složce žádný z těchto kandidátů
nezůstal.

## Zachováno a skutečně načítáno

- [`skills/product_knowledge.md`](../skills/product_knowledge.md) zůstal
  beze změny. `Brain.load_skills_for_agent()` jej načítá pro scout, writer,
  handler, sender a LinkedIn agenty. Jde o agentní skill, nikoli položku
  schválenou přes importní workflow; jeho tvrzení proto nelze považovat za
  lidsky ověřená jen na základě načtení.
- [`skills/communication_knowledge.local.md`](../skills/communication_knowledge.local.md)
  zůstal beze změny a je jediným povoleným zdrojem importu výňatků.
  Do agentních promptů se přímo nenačítá; využívá jej knowledge importer.
- Importní allowlist v [`knowledge_ingest.py`](../sellbird/knowledge_ingest.py)
  obsahuje pouze tento lokální soubor. Odstraněné kandidáty nelze přes importer
  načíst ani stageovat.
- Přehled v [`SOURCE_OF_TRUTH.md`](./SOURCE_OF_TRUTH.md) zachovává původní
  témata a pravidla kandidátů jako historický text. Nefunkční odkazy na
  odstraněné soubory byly odstraněny; odkazy na zachované a relevantní
  dokumenty byly ověřeny.

## Schvalování a bezpečnostní hranice

- Import vytvoří položky pouze jako `pending` / `unverified`; schválení
  jednotlivých položek vyžaduje oprávněného člověka.
- Schválení ověřuje aktuálnost zdrojového souboru; změněný nebo nedostupný
  zdroj vyřadí navázané znalosti z výběru.
- Neschválené, neověřené a zastaralé položky se nepoužijí jako schválené
  znalosti při výběru DB položek. To však neomezuje přímé načtení
  `skills/product_knowledge.md` do agentních promptů: soubor je stále
  neověřený a kód jej načítá bez approval checku. Před AI zákaznickým provozem
  je nutné jeho obsah lidsky ověřit nebo doplnit fail-closed runtime gate.
- Nebylo provedeno automatické schválení ani změna znalostí v databázi.

## Ověření

Příkaz:

```text
.venv/bin/pytest -q tests/test_knowledge_ingest.py tests/test_operator_center.py tests/test_sales_workflow_e2e.py tests/test_email_style.py tests/test_brain_transport.py tests/test_writer_feedback.py tests/test_writer_email_rules.py tests/test_prompt_injection.py tests/test_yc_startups.py tests/test_outbox_native.py tests/test_site_facts.py tests/test_scout_profile_search_gate.py tests/test_workspace_home.py
```

Výsledek: **351 passed**. Pytest vypsal 1 144 deprecation warnings z
`pytest-asyncio`; žádný test neselhal.

Další kontroly:

- Syntaxe upravených Python souborů přes `py_compile`: **OK**.
- `git diff --check`: **OK**.
- Lokální Markdown odkazy v `SOURCE_OF_TRUTH.md`: všechny cíle existují.
- Vyhledání cest do `docs/knowledge_candidates/` a allowlistu v aktivním
  kódu, konfiguraci a dashboardu: bez nálezů.

## Databáze, konfigurace a zbývající stav

V rámci této fáze nebyla provedena žádná databázová migrace ani zápis;
relevantní testy používají izolované testovací databáze. `.env`,
`sellbird.yaml` a `sellbird.local.yaml` nebyly změněny. Nebyly odeslány
e-maily, spuštěny kampaně ani aktivován autopilot. Žádné změny nebyly
commitnuty ani pushnuty.

Centrální dokument i původní `product_knowledge.md` stále vyžadují lidské
ověření před tím, než budou považovány za schválenou zákaznickou znalost.
Lokální komunikační znalost lze stageovat, ale její výňatky vyžadují
individuální schválení.
