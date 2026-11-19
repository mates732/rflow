# R Flow for macOS

R Flow is a native SwiftUI window around Sellbird's existing local
dashboard. It starts the Python dashboard on loopback, keeps the authentication
token in the local protected token file, and loads the real dashboard UI. It
does not copy, migrate, or initialize a second database.

## Requirements and build

- Apple Silicon Mac with macOS 13 or newer.
- Xcode Command Line Tools (`xcode-select --install`).
- A Sellbird source checkout with its `.venv` and dependencies installed.

From the repository root, build the local arm64 app and installer:

```bash
bash desktop/macos/build-dmg.sh
```

To keep an existing build untouched, set `RFLOW_BUILD_DIR`, `RFLOW_DIST_DIR`,
and `RFLOW_DMG_NAME` to separate output locations before running the script.

The outputs are:

- `build/macos/R Flow.app`
- `dist/R-Flow-Apple-Silicon.dmg`

Open the DMG and drag R Flow to Applications. This local build is ad-hoc
signed and is not notarized. macOS may require Control-click → Open the first
time. It is not signed with an Apple Developer ID.

## Data and runtime

This local-build app uses the source checkout recorded at build time. The
checkout, `.venv`, and its configuration must remain available at that path;
use **Project folder** in the app to select another installed checkout. The
app sets `SELLBIRD_HOME` to that checkout, so its existing `data/` directory,
configuration and SQLite database remain in place.

The app starts only the dashboard server. It does not start the Sellbird
heartbeat or send email when opened. Use **Acquisition** to run research or
draft generation explicitly. While the app is open, it checks the configured
mailbox every two minutes using safety-only inbox synchronization. That sync
stores incoming messages and never runs Claude analysis or sends a response.
The dashboard refreshes its inbox and handoff lists automatically. macOS
notifications are requested for newly detected `needs_human` handoffs; the
dashboard remains the durable source of truth if notifications are disabled.

To answer a message, write a reply in Inbox, choose **Preview reply**, inspect
the recipient, content, and thread headers, then choose **Send email** and
confirm the system prompt. The API stages it in the existing Outbox and sends
that single approved item through the existing Sender and SMTP provider. The
send is blocked unless the primary operator, recipient authorization, email
verification, suppression, manual-approval, Pause All, and send kill-switch
checks pass. Approval and send outcomes are recorded in the existing audit
history. A reply whose delivery outcome is uncertain is not retried; check the
mailbox's Sent folder.

Existing schedule settings remain stored for compatibility but are not
executed by the app. `sellbird run` is a retired no-op compatibility command.

When R Flow closes, it terminates only the dashboard process it started.
Closing the app does not stop a dashboard that was already running elsewhere.
Pause All and the sending kill switch remain separate controls: Resume does not
clear the sending kill switch.

The Settings tab offers **Manual**, **Approval Queue**, and **Automatic**
sending modes. R Flow defaults to Manual Review and never enables automation
when it starts. Any change to sending mode requires operator action and
continues to use the backend eligibility, suppression, approval, and technical
gates.

## Open at login

After copying the app to Applications, open **System Settings → General → Login
Items**, click **+** under **Open at Login**, and select **R Flow.app**. To stop
launching it automatically, remove it from that list. The app does not start
the heartbeat or an automatic sender at login.

The dashboard token is read from the checkout's owner-only
`data/dashboard-token` file and held only in app memory for local requests. It
is not stored in `UserDefaults` or included in notifications. The app uses the
same project database and mailbox as the dashboard.

## Uninstall

Quit R Flow and move `R Flow.app` from Applications to Trash. This does not
delete the source checkout, `.env`, configuration, or database. Remove those
separately only if you intend to remove the Sellbird project and its data.

## Intel Macs

The supplied DMG is built for the Mac used to run the build script. An Intel
build has not been produced or tested.
