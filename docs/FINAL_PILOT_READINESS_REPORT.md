# Historický report připravenosti na pilot

Tento report byl nahrazen aktuálním
[PRODUCTION_ACTIVATION_REPORT.md](./PRODUCTION_ACTIVATION_REPORT.md), který
odpovídá e-mailovému acquisition scope R FLOW.

Původní verze popisovala experimentální telephony summary endpoint. Jeho
runtime route, auth výjimka, konfigurace, dashboardové prvky, implementace,
testy a integrační dokumentace byly následně odstraněny. Historický SQL
migration v29 zůstává beze změny kvůli pravidlu neměnit pořadí ani obsah
existujících migrací; jeho legacy tabulka není používána aplikací a není
launch blockerem.

Pro aktuální databázi, testy, e-mailové integrace, schválené znalosti a
zbývající launch podmínky použij výše odkazovaný report a
[PILOT_OPERATIONS_RUNBOOK.md](./PILOT_OPERATIONS_RUNBOOK.md).
