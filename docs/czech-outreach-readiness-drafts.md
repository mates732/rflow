# Czech outreach readiness — drafts only

These are preparation materials, not legal advice, operator approval, evidence,
or permission to contact anyone. Nothing in this document activates sending.

## Recepce.tech proposition — DRAFT / NEEDS HUMAN REVIEW

The available private product notes describe a virtual telephone receptionist.
This repository implements Sellbird's outreach workflow, not the receptionist
service itself. It contains no product implementation or test evidence proving
the receptionist's specific features. The wording below therefore states only
the general offer and makes no measurable or technical promise.

**Short email version**

> Recepce.tech připravuje virtuální telefonní recepci pro firmy, které chtějí
> část příchozích hovorů vyřizovat virtuálně. Dává smysl probrat, zda by takové
> řešení odpovídalo i vašemu provozu?

**Longer internal description**

> Recepce.tech nabízí návrh virtuální telefonní recepce pro podniky, které
> přijímají zákaznické hovory. Konkrétní rozsah služby, její dostupnost,
> telefonní a kalendářová propojení, jazyky, zacházení s hovory a podmínky
> nasazení se musí posoudit a ověřit pro každý projekt zvlášť. Tento popis
> nepotvrzuje, že určitá funkce již existuje nebo je připravena pro konkrétní
> podnik.

**Claims requiring operator verification before use**

- Which call-handling functions are implemented, tested, and available now.
- Supported languages, hours of operation, call volumes, and service levels.
- Phone-number setup, handoff, recording/transcription, and any calendar or
  booking integrations.
- What caller information is collected, where it is stored, and who can access
  it.
- Whether a live demonstration is available and what it actually demonstrates.
- Any compatibility, implementation timeline, price, or operating-cost claim.

Do not add 24/7 availability, first-ring pickup, appointment booking, SMS,
integrations, customer references, outcome claims, or guarantees without
current evidence and human approval.

## Reply-based opt-out — DRAFT / NEEDS HUMAN REVIEW

> Pokud si nepřejete další obchodní e-maily, odpovězte prosím slovem ODHLÁSIT.

This is compatible with the deterministic Czech opt-out matcher in
`sellbird/agents/handler.py`: it normalizes case and Czech diacritics and
recognizes `odhlásit` as well as common variants such as `odhlaste`,
`neposílejte` and `nekontaktujte`. A matched reply is stored as a suppression,
marks the prospect opted out, and cancels pending outbox messages. The wording
has not been legally reviewed and is not yet set as the effective footer.

## Privacy notice — DRAFT / NOT PUBLISHED

**Controller and contact — operator must complete**

- Controller's full legal name: `[DOPLNÍ PROVOZOVATEL]`
- Registration number, if applicable: `[DOPLNÍ PROVOZOVATEL]`
- Postal address: `[DOPLNÍ PROVOZOVATEL]`
- Privacy contact email or other monitored contact: `[DOPLNÍ PROVOZOVATEL]`
- Published notice URL: `[DOPLNÍ PROVOZOVATEL — URL NEEXISTUJE V EVIDENCI]`

**Scope.** This draft concerns Sellbird's business-prospecting workflow for
Recepce.tech. The repository does not implement the virtual receptionist's
telephone service. Processing of callers' voice, transcripts, recordings,
appointments, or customer data must be assessed and covered separately before
that product is offered; this draft does not describe or authorize it.

**Data and purposes.** Sellbird can store business names, websites, business
descriptions, locations, public contact details, and source URLs. Where
identified people are collected, it can also store names, work email addresses,
job titles, phone numbers, and public professional information. It stores
prospect status and qualification notes, contact-source evidence, deliverability
check results, authorization metadata and evidence references, suppression
records, campaign/outbox state, and email subjects, bodies, delivery metadata,
and replies. Operational records can include timestamps, run results, and
error/action details. The intended purposes are researching and qualifying
business prospects, documenting contact-source and authorization checks,
preparing and (only after separate approval) sending relevant business
communications, handling replies and opt-outs, preventing duplicate or
suppressed contact, and operating and securing Sellbird.

**Sources.** Information may come from a business's own publicly accessible
website and contact pages, a search/discovery provider when enabled, the
operator, and direct email correspondence. A public address is a source fact,
not consent or other authorization. A deliverability result is not marketing
authorization.

**Legal basis and eligibility — operator must complete.** `[PROVOZOVATEL MUSÍ
URČIT A ZDOKUMENTOVAT PRÁVNÍ ZÁKLAD PRO KAŽDÝ POUŽITÝ ÚČEL A POSOUDIT PRAVIDLA
OBCHODNÍCH SDĚLENÍ.]` No legal basis, consent, customer exception, or right to
contact is asserted by this draft. Sellbird's strict Czech workflow requires
separate recipient-specific authorization evidence and blocks public-email-only
records.

**Retention — operator must define.** The application stores records in SQLite,
including conversation history and suppression records. The reviewed
implementation does not establish a general automatic deletion schedule or a
fixed retention period for these records; backups may also retain copies.
`[PROVOZOVATEL MUSÍ STANOVIT A ZDOKUMENTOVAT DOBY UCHOVÁVÁNÍ PODLE KATEGORIE
ÚDAJŮ, VÝMAZ, ZÁLOHY A ODŮVODNĚNOU DOBU POTŘEBNOU K RESPEKTOVÁNÍ ODHLÁŠENÍ.]`
Do not publish a guessed duration.

**Recipients and processors — verify actual deployment before publication.**

- The operator and authorized users of the Sellbird instance.
- The hosting and backup providers selected by the operator: `[DOPLNIT
  POSKYTOVATELE, UMÍSTĚNÍ A PODMÍNKY]`.
- The configured email service, which may receive message content, sender and
  recipient addresses, headers, delivery events, and replies:
  `[DOPLNIT SKUTEČNÉHO SMTP/IMAP POSKYTOVATELE A SMLOUVNÍ PODKLADY]`.
- Reoon receives a candidate email address when the strict workflow runs the
  selected verification check. This check is only for deliverability, not
  permission to send. Its processor and transfer review is tracked separately
  in `docs/reoon-processor-review.md`; unknown points must remain marked
  UNVERIFIED.
- Search/discovery services and the configured model provider may receive
  query or prompt data when their optional workflows are enabled:
  `[DOPLNIT POUZE SKUTEČNĚ POUŽITÉ POSKYTOVATELE A ROZSAH DAT]`.

The actual active providers, their contracts, subprocessors, and access must be
confirmed for the deployed configuration. Do not copy the list of supported
integrations into a published notice as though each were in use.

**International transfers — operator must complete.** The deployment's hosting,
mail, verification, search, backup, or model providers may process data outside
the EEA. Their actual locations, transfer destinations, onward recipients, and
applicable safeguards have not been established here. `[DOPLNIT POSOUZENÍ
SKUTEČNÝCH PŘENOSŮ A DOKUMENTOVANÉ ZÁRUKY; NEUVÁDĚT PŘEDPOKLÁDANOU LOKALITU.]`

**Rights and requests — operator must complete.** Requests should be sent to
`[DOPLNIT MONITOROVANÝ KONTAKT SPRÁVCE]`. The operator must establish a process
to verify and route requests, respond within applicable deadlines, correct or
delete eligible records, and retain only records that must be kept to honor
valid objections or other documented obligations. The applicable rights and
any complaint contact must be reviewed for the actual processing and
jurisdictions before publication.

## Recipient authorization evidence checklist

The current strict schema in `sellbird/outreach.py` accepts only
`prior_consent` or `existing_customer` as the authorization basis. Each record
is tied to an exact email, company, named legal sender, and exact purpose; it
needs a private evidence reference, reviewer, timezone-aware grant and expiry,
documented GDPR basis and transparency, and must not be revoked or expired.

- For `prior_consent`, retain evidence of prior, informed consent for this
  sender, this address, and this purpose; record how and when it was obtained.
- For `existing_customer`, document all required conditions: obtained during a
  sale, the sender's own similar service, and an opt-out offered at collection.
- Keep evidence of the privacy information shown and the documented data
  protection basis. A reviewer must verify the evidence, not merely fill fields.
- A public listing, a guessed/pattern-derived address, a successful Reoon
  check, an email reply unrelated to consent, or a model decision is not
  authorization.
- Retain evidence privately; never put recipient data or evidence into source
  control. A template with placeholders is at
  `docs/templates/czech-outreach-authorization.example.json`; it is not valid
  evidence and must not be loaded.

## Sender and activation checklist

Complete and review the following with genuine operator evidence. Do not enter
placeholders into the effective configuration or production database.

1. `compliance.czech_outreach.legal_name`, `registration_id`,
   `compliance.postal_address`, and `persona.email`. The current strict code
   requires a nonblank `registration_id` even where an ID may not apply; the
   operator must resolve that requirement truthfully, not insert a placeholder.
   Confirm the SMTP identity matches the approved sender.
2. Verify and document the sender identification; then set
   `compliance.czech_outreach.identification_reviewed` only after review.
3. Agree and review `compliance.czech_outreach.value_proposition`. Verify every
   product claim. Publish and test an accessible notice before setting
   `compliance.czech_outreach.privacy_url`.
4. Human-review `compliance.opt_out_line`; it must direct the recipient to
   reply, and the reply handler must be tested. The proposed wording above is
   not yet approved.
5. Keep `compliance.czech_outreach.verifier: reoon` only if Reoon is the
   selected provider and its key is available in the environment. Complete the
   processor and transfer review and retain a genuine private evidence
   reference before setting `processor_reviewed` or
   `processor_evidence_ref`.
6. For each recipient, review and record the exact authorization evidence
   before the strict workflow can verify or create a prospect. Reoon does not
   authorize contact.
7. Confirm a valid Czech ICP, current validated profile and exact public source,
   current email syntax/domain/deliverability checks, no suppression, and the
   daily cap of five or less. Risky email and follow-ups must remain disabled.
8. Verify SMTP/IMAP settings and encrypted ports, sender identity, and recent
   successful IMAP/reply processing. Confirm any external campaigns have been
   stopped with independently reviewed evidence.
9. Review the final configuration and its digest, then create a separately
   reviewed, timezone-aware activation record with private evidence, reviewer,
   remote-campaign stop confirmation, and an expiry no more than 30 days after
   grant. Activation does not enable sending or clear the kill switch.
10. Only after all gates pass, a human may separately enable the intended
    workflow, inspect the Outbox, and approve individual messages. Do not enable
    sending or run a production cycle as part of this preparation.

## Current safe state

The local override selects Reoon, keeps risky addresses and follow-ups disabled,
requires approval, caps sending at five, and keeps email sending and the daily
workflow disabled. No Czech activation was created. Missing identity,
proposition, notice, authorization, processor evidence, and human reviews remain
real blockers.

## Future commands — do not run during preparation

After all evidence and configuration have been supplied and reviewed:

```bash
source .venv/bin/activate
sellbird status
sellbird outreach-authorize --evidence-file /private/path/recipient-authorization.json
sellbird outreach-activate --evidence-file /private/path/activation.json
sellbird outbox
sellbird run
```

The authorization and activation files must be genuine, recipient-specific or
operator-reviewed evidence kept outside the repository. Neither command sends
mail. `sellbird run` must not be used until all blockers are resolved, the
operator deliberately enables the reviewed sending/workflow settings, and
individual messages have been explicitly approved in the Outbox. No such action
is authorized here.
