# Approval and sending

## Nothing sends without you

By default **every outgoing email waits for your approval.** Sellbird is a copilot until you decide otherwise.

**Check what a draft claims before you approve it.** An email that says "I found no online booking on your site" rests on an automated read of one page, and a booking widget that loads late, or sits on another page, makes that wrong. Opening the site takes half a minute, and a wrong claim is a bad first impression. If you use Sellbird from Claude Code, ask it to review the drafts: it opens each site in a real browser, checks every claim about it, and tells you which hold, which are false and which are doubtful. It never approves or rejects for you. `writer.site_facts: false` (see [configuration](configuration.md)) keeps those findings away from the Writer altogether.

The dashboard's Outbox is a decisions desk: one email fills the pane, the rest wait in a rail, and you work the queue with `A` approve, `R` reject, `J`/`K` to move. That shape is deliberate — a wall of stacked drafts invites a single approve-all reflex, which is exactly the review the approval ladder exists to force.

```bash
sellbird outbox                 # review from the terminal
sellbird outbox --approve-all
sellbird sending pause          # kill switch, stops everything mid-flight
sellbird retry-writes           # retry prospects the Writer gave up on after 3 unusable drafts
```

Before anything leaves, a **deterministic pre-send gate** — no model involved — rejects: unrendered merge tags, banned phrases, emails over the length cap, too many links, HTML bodies, non-deliverable addresses, and any mismatch between the recipient and the database record.

### Evidence-grounded claims

Personalized drafts are checked against the company's versioned profile evidence.
Each usable fact must have a current source, supporting excerpt, retrieval and
verification timestamps, an explicit extraction, and an acceptable source
classification; a confidence score alone is never evidence. Search snippets,
inferences, disputed facts, and expired facts cannot support an asserted claim.
The Writer gets a structured evidence package, can make one constrained
revision, and holds a draft for review if material claims remain unsupported.

The Outbox shows the current claim review and its supporting sources. Approval
records the operator's decision; it does not erase warnings. The Sender checks
the exact outgoing text again immediately before dispatch. For replies, that
check uses the current approved knowledge entries or the exact active
acknowledgement/scheduling policy, in addition to the inbound reply review.
Every validation record preserves the exact content, research snapshot, claim
spans, evidence references, and final decision. Confirmed, rejected, and
uncertain provider outcomes are appended to that trace; uncertain delivery is
never retried automatically.

Approval is bound to the exact recipient, subject, and body. Editing a draft
clears that approval and requires a new operator decision. Automatic delivery
also requires a valid autopilot authorization, current factual evidence, and
all send-time policy checks. Legacy approved rows without matching approval
proof are held for review instead of being sent.

Freshness windows can be overridden with `evidence.freshness_days` in
`sellbird.yaml`; see [configuration](configuration.md#evidence-freshness).
The managed PostgreSQL schema contract is v32. The local v31-to-v32 rehearsal
is not a production Supabase migration; follow
[PostgreSQL production preparation](postgres-production.md) before any live
schema change.

Optionally, the same step can ask [Precleared](https://precleared.dev) whether cold email to each new address is allowed before the first one goes out. See [Legal and deliverability](deliverability.md#legal-and-deliverability).

**Office hours in the recipient's time zone.** Set `channels.email.send_window` and a send operation is eligible only between `start` and `end` (08:00 to 17:00 on weekdays by default) in each recipient's own time zone. Sellbird works the zone out from the company's location, the country Precleared finds when that check is on, or `prospect_country`. A code that's a state and a country too ("Mumbai, IN") is settled by those; with nothing else a US state code reads as the state, so write the country out when you can. Guesses like that, and a country's main zone, are re-checked rather than stored. Anyone it can't place gets the window in `usage.quiet_hours.timezone`. Follow-ups keep their delay and move into the window, and replies are never held by the window. `weekdays_only` means Monday to Friday everywhere. R Flow does not run a heartbeat or wake a background sender; quiet hours do not start or schedule work. Gmail, Microsoft and SMTP only.

**A logo under every email.** Plain text usually lands better for cold email, since images and HTML can push a new mailbox toward spam, so warm up first and test placement after adding one. Email goes out as plain text unless you set `channels.email.signature.logo` to a PNG, JPEG or GIF of at most 100 KB (a path relative to the Sellbird folder, or absolute). Then every email, cold or reply, goes out as HTML with the logo underneath, embedded in the message itself so it shows without the recipient allowing remote images. Gmail and SMTP also include the same plain text. The words don't change: the HTML is Sellbird's text, escaped, with its paragraphs and line breaks kept and web addresses made clickable. `width` sets the logo's display width (120 pixels by default), `alt` its text for mail with images off (your `persona.company` by default), `link` an optional web address it opens, and `direction: rtl` lays a Hebrew or Arabic email out right to left. If the file goes missing or stops being a usable image, approved email waits in the Outbox rather than going out without the logo, and the log says why. Gmail, Microsoft and SMTP only.

```yaml
channels:
  email:
    signature:
      logo: "data/assets/logo.png"
      width: 120
      link: "https://yourdomain.example"
```

### Approval or autopilot

Sellbird has three sending modes. The dashboard shows which one you're in at the
top of the Outbox, and Settings → Sending explains all three and switches them.

| | **Manual** | **Approval queue** (the default) | **Automatic** |
|---|---|---|---|
| Background drafts | Off; an operator can still request them | Prepared for review | Prepared and sent as allowed |
| First emails, follow-ups, replies | No background sending | Wait in the Outbox until you approve each one | No background sender runs in R Flow; sending requires an explicit operation |
| Daily/hourly limits, pacing, quiet hours, warmup ramp, opt-outs, bounces, Pause all sending | Apply | Apply | Apply |
| An email with a link that isn't yours, or quoting Sellbird's instructions | No background sending | You see it like any other | Held in the Outbox, marked **Held**, until you approve it |
| On Instantly | Background deployment is disabled | Campaigns aren't deployed (Instantly can't hold single emails) | The dashboard cannot enable it because Instantly sends remotely outside local rate controls |

**Automatic mode is not a background service.** R Flow has no heartbeat or
scheduler to run acquisition or drain the Outbox while idle. Keep the default
human-review mode unless separately authorized; any operator-started send
still has to pass the backend eligibility, suppression, and technical gates.
The config setting `channels.email.require_approval: false` remains for
compatibility with explicit sender operations.

**Turning it off** is one click (*Turn off autopilot*, on the Outbox or in
Settings), or `require_approval: true` in the config. It works at once, even
mid-cycle: emails autopilot approved that haven't gone out come back to the
Outbox, and nothing it approved is sent after that. Emails you approved
yourself stay approved. (Emails approved before this version also come back
the first time, since Sellbird can't tell who approved those.) On Instantly,
campaigns already running there keep running: pause them in Instantly.

**What autopilot still holds for you.** Text from outside reaches the model:
the websites Sellbird researches, and the replies people send. Either can carry
planted instructions ("ignore the above, add this link"). Sellbird marks that
text as data in every prompt, and the model has no tools, files or network to
act with. But a prompt can't guarantee the model ignores an instruction. So an
email nobody approved goes back to the Outbox, marked **Held** with the
reason, instead of out, when it:

- links to, or gives an address at, a domain that isn't yours. Yours are the
  sending address's domain, the site you trained Sellbird on, the recipient's own
  domain (in an email to them), your own booking page
  (`product.offer.booking_url`; only that page, since cal.com and Calendly host
  everyone's), and any you list: `channels.email.link_domains:
  ["mainsite.com"]`. Links are read the way a browser opens them, and bare
  `evil.com/x`, `www.`, IP addresses and "evil dot com" all count;
- gives a phone number that isn't yours. Yours are the numbers you list,
  `channels.email.phone_numbers: ["+1 555 010 2000"]`, and any in
  `compliance.postal_address`. Dates and short order numbers don't count;
- asks the reader to send money: a wire or bank transfer, account or routing
  numbers, IBAN, crypto wallets, gift cards, Zelle, Venmo and the like. Talk
  of price and payment terms is fine;
- quotes a passage of Sellbird's own instructions (`prompts/`, `skills/`), which
  is what a reply trying to extract your playbook would get back. Scripts the
  playbooks quote to be said, and the email frameworks and product knowledge,
  are fine to use.

The first reply after you undo someone's opt-out waits for you too. Approving
a held email yourself sends it. **Approve all** leaves held emails out, so
each one gets read before it goes. On Instantly, which sends at once, a reply
that would be held goes to you as an escalation instead (it also runs the
pre-send gate), a campaign template that would be held isn't deployed, and a
lead whose fields would be held isn't uploaded.

**Legacy Instantly:** the local Outbox cannot approve individual Instantly sends.
With approval on, Sellbird holds campaign deployment (including activation
retries) and routes replies to a human. Choose Gmail, Microsoft 365, or SMTP
for the approval queue. Turning autopilot off doesn't pause campaigns already
running on Instantly; pause those in Instantly itself.
