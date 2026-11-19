# Reoon email verification — processor review

**Status: TECHNICAL FACT-FINDING COMPLETE / OPERATOR AND CONTRACT REVIEW
INCOMPLETE.** This is not a DPA, transfer assessment, legal approval, or
permission to disclose recipient data. Do not set
`compliance.czech_outreach.processor_reviewed: true` or populate
`processor_evidence_ref` on the basis of this document.

## What Sellbird sends

The strict Czech contact-collection path in `sellbird/outreach.py` first checks
the public-address source, suppression status, and a stored, valid
recipient-specific authorization. It then selects exactly the configured
verifier. With `compliance.czech_outreach.verifier: reoon`, it calls
`verify_reoon()` in `sellbird/integrations/email_finder.py`.

The request is an HTTPS GET to
`https://emailverifier.reoon.com/api/v1/verify` with these query parameters:

- `email`: the exact candidate address found on the business's own website.
- `key`: the Reoon API key.
- `mode`: `power`.

The request does not include the person's name, company name, or authorization
record. Sellbird stores the returned verification verdict and catch-all status
locally. Reoon's published API instructions describe Power mode as an in-depth
check; the product pages say it checks mailbox response without sending an
email. A verifier result is only evidence about deliverability, never
authorization to send commercial email.

Because the email address and API key are query parameters, the operator should
confirm how the deployed HTTP client, any proxy, and the provider handle URL
logging. The current Sellbird error log no longer includes the address or key,
but that does not establish how Reoon or infrastructure logs the request.

## Officially documented statements and gaps

| Topic | What the reviewed official source says | Review status |
|---|---|---|
| Purpose and processing | Reoon describes verifying email addresses using DNS/MX and mailbox-server checks. The Privacy Policy says verification data may be checked to improve verification quality. | DOCUMENTED BY PROVIDER; scope for this specific API integration needs contractual confirmation. |
| Data and retention | The Privacy Policy says uploaded data is stored for 15 days by default, can be deleted earlier in the dashboard, and task statistics (including creation time and counts) remain. Product pages repeat a 15-day deletion statement. | 15 days is documented for uploaded data. Whether that precise retention applies to individual API requests, API logs, and all copies is UNVERIFIED. Do not promise 15-day deletion for this integration. |
| Sharing and access | Reoon states it does not share or sell uploaded data and says a limited number of staff may access it for service improvement. | Provider statement only. No independent audit evidence or contractual API-specific commitment was located. |
| Security | The Privacy Policy states AES-256 encryption for data on its servers and restricted staff access. | Provider statement only; implementation scope, key management, transport details beyond HTTPS API docs, and independent certification are UNVERIFIED. |
| Processing location | Product pages mention multiple servers in different locations/regions but identify no countries, hosting vendors, or data-residency commitment. | UNVERIFIED. |
| Subprocessors | No public subprocessor list or notification process was located. | UNVERIFIED. |
| DPA / Article 28 terms | No public DPA or API-specific processing addendum was located in the reviewed official pages. | UNVERIFIED; request written terms directly from Reoon. |
| International transfers | The reviewed Privacy Policy and Terms do not identify an applicable transfer mechanism such as SCCs or an adequacy decision. | UNVERIFIED; no transfer evidence available. |
| Contracting entity | The contact page identifies Reoon Technology in Bangladesh; the Terms refer to the law of the Netherlands. The pages do not reconcile the difference or identify the relevant contracting entity for this API account. | UNVERIFIED; obtain clarification in writing. |
| Rights | Reoon's Privacy Policy lists rectification, erasure, restriction, and objection and says it responds to requests within one month. | Public statement; does not establish the operator's own request-handling responsibilities or a processor agreement. |

These are statements found in public materials, not verified operational
controls. In particular, "multiple regions" does not establish a processing
country, and a public privacy policy does not substitute for an executed DPA.

## Evidence required before approval

Request and review documents for the specific API account and service:

1. The contracting legal entity, controller/processor roles, and the parties'
   relationship for verification submissions.
2. A signed DPA or equivalent written processing terms covering the API,
   purposes, instructions, confidentiality, security, assistance, deletion,
   audit, breach notification, and subprocessors.
3. Current subprocessor list, change-notification process, hosting vendors,
   support access, and all processing/storage locations.
4. An API-specific retention and deletion statement, including request logs,
   results, backups, derived/statistical data, and deletion confirmation.
5. The applicable international-transfer mechanism and any required transfer
   assessment and supplementary safeguards for the actual destinations.
6. Security evidence and an incident-response contact suitable for the
   operator's review.

Store the genuine reviewed documents in the operator's private evidence
repository. Only after the operator has reviewed them should a private,
durable reference be entered in `compliance.czech_outreach.processor_evidence_ref`
and `processor_reviewed` be considered. This repository intentionally contains
no fabricated reference or approval.

**Proposed reference convention (placeholder only; not evidence):**
`[PRIVATE_EVIDENCE_STORE]/processors/reoon/[ACCOUNT_ID]/[REVIEW_DATE]`.
Replace it only after the actual account-specific documents and review are
stored. Do not copy this placeholder into the effective configuration.

## Official sources reviewed

- [Reoon Email Verifier API documentation](https://www.reoon.com/articles/api-documentation-of-reoon-email-verifier/) — HTTPS GET endpoint, email/key/mode parameters, Power mode.
- [Reoon Privacy Policy](https://www.reoon.com/privacy-policy/) — verification-data handling, 15-day default for uploaded data, remaining task statistics, provider security statements, and rights.
- [Reoon Terms and Conditions](https://www.reoon.com/terms-and-conditions/) — governing-law wording and general service terms.
- [Reoon Email Verifier product page](https://www.reoon.com/email-verifier/) — verification workflow, multiple-region server claims, data-security and retention claims.
- [Reoon Email Verifier service page](https://emailverifier.reoon.com/) — API product description and 15-day uploaded-data statement.
- [Reoon Contact page](https://www.reoon.com/contact-support/) — organization/contact information published by Reoon.

No separate public DPA, subprocessor list, security certification, named
processing location, or transfer safeguard was found in the reviewed official
materials. Re-check these sources and obtain account-specific terms before any
recipient address is sent to the service.
