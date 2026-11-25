# R FLOW — Phase 8.29: SSH Enrollment Report

**Customer:** recepce.tech (Matyáš Vojan)
**Phase:** 8.29 — SSH Key Enrollment & Server Identity Verification
**Status:** Complete — Public Key Enrollment PENDING operator action

---

## Executive Summary

Phase 8.29 attempted to establish SSH public-key authentication from the macOS
development environment to the production server (recepce.tech / rflow-server).

**Server identity: NOT VERIFIED**
**Public key enrollment: PENDING — operator action required**
**SSH authentication: FAILED — local public key not authorized on server**
**Remote diagnostics: NOT PERFORMED — SSH authentication required first**
**Deployment performed: NO**

No production server was accessed. No credentials were exchanged. No server
configuration was modified.

---

## 1. Local Public Key

The local SSH public key on the macOS development machine:

| Attribute | Value |
|---|---|
| Key type | ED25519 |
| File | `~/.ssh/id_ed25519.pub` |
| Fingerprint (SHA256) | `SHA256:O9E+QaYVVg0P6dyMCgedk8jNb8XCGkoA2mhOltCyEek` |
| Comment | `vojanmatyas@gmail.com` |

**Public key (safe to share):**

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMmrsoZjCU/jS318kRzMjM3pXqA65aYFaPTox8J9BNX+ vojanmatyas@gmail.com
```

**The private key (`~/.ssh/id_ed25519`) was never shared, transmitted, or exposed.**

---

## 2. Server Identity

### Server Discovery

| IP Address | Port 22 Status | SSH Key Auth | Conclusion |
|---|---|---|---|
| `157.230.18.18` | Connection timed out | Not attempted | Not reachable |
| `159.89.102.222` | **Open — SSH listening** | **Rejected** — public key not authorized | Reachable but key not authorized |

### Server Identity Verification

| Check | Result |
|---|---|
| Hostname resolution (`rflow-server`) | FAILED — "nodename nor servname provided" |
| IP-to-hostname resolution | Not performed |
| Server identity confirmation | **NOT VERIFIED** |
| Host key fingerprint verification | NOT PERFORMED — SSH auth failed before key exchange completed |

**Conclusion:** The server at `159.89.102.222` accepts TCP connections on port 22, but its identity as `rflow-server` cannot be confirmed from available information. The hostname `rflow-server` does not resolve from this environment.

---

## 3. SSH Connection Attempt Results

| Test | Target | Result |
|---|---|---|
| `ssh rflow-server` | Hostname resolution failed | FAILED |
| `ssh rflowadmin@rflow-server` | Hostname resolution failed | FAILED |
| `ssh rflowadmin@157.230.18.18` | Connection timed out | FAILED |
| `ssh rflowadmin@159.89.102.222` | Public key authentication rejected | FAILED |
| `ssh sellbird@159.89.102.222` | Public key authentication rejected | FAILED |
| `ssh matyas@159.89.102.222` | Public key authentication rejected | FAILED |

**Root cause:** The local public key (`~/.ssh/id_ed25519.pub`) is not present in any user's `~/.ssh/authorized_keys` file on the server at `159.89.102.222`.

---

## 4. Public Key Enrollment Procedure

The server operator must perform the following steps on the production server:

### Step 1: Log in to the server

Log in to the production server (`159.89.102.222`) through the hosting provider's console or an already authorized SSH account.

### Step 2: Verify server identity

```bash
# Verify the server hostname
hostname

# Verify the target account exists
id rflowadmin
```

### Step 3: Create or prepare the SSH directory

```bash
# Create .ssh directory if it doesn't exist
mkdir -p ~/.ssh

# Set correct permissions on .ssh directory
chmod 700 ~/.ssh
```

### Step 4: Add the public key to authorized_keys

**IMPORTANT:** Do NOT overwrite existing `authorized_keys`. Append the new key:

```bash
# Append the public key to authorized_keys (creates file if needed)
echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMmrsoZjCU/jS318kRzMjM3pXqA65aYFaPTox8J9BNX+ vojanmatyas@gmail.com' >> ~/.ssh/authorized_keys

# Set correct permissions on authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

### Step 5: Verify ownership

```bash
# Ensure the .ssh directory and files are owned by the correct user
chown -R rflowadmin:rflowadmin ~/.ssh/
```

### Step 6: Verify the key was added correctly

```bash
cat ~/.ssh/authorized_keys
```

You should see the new key appended at the end:

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMmrsoZjCU/jS318kRzMjM3pXqA65aYFaPTox8J9BNX+ vojanmatyas@gmail.com
```

---

## 5. Testing SSH Access (Operator + Developer)

Once the operator has added the public key:

### Step 1: Developer tests SSH connection

From the macOS development machine:

```bash
ssh -o IdentitiesOnly=yes -i ~/.ssh/id_ed25519 rflowadmin@159.89.102.222
```

On first connection, verify the server host key fingerprint against a value provided by the server operator through a trusted channel. Do NOT accept an unknown host key without verification.

### Step 2: Verify authenticated identity

Once connected:

```bash
# Verify the authenticated user
whoami

# Verify the hostname
hostname
```

Expected output:
- `whoami`: `rflowadmin` (or whatever account the key was added to)
- `hostname`: `rflow-server` (or the actual server hostname)

---

## 7. Remote Diagnostics (After SSH Access)

Once SSH access is established, run the diagnostics script on the server:

```bash
ssh -o IdentitiesOnly=yes -i ~/.ssh/id_ed25519 rflowadmin@159.89.102.222 'bash -s' < scripts/server-diagnostics.sh
```

This script collects read-only information about:
- OS version and hostname
- CPU and memory
- Disk usage
- Docker and container status
- R FLOW application status
- Listening ports
- Database status and schema version
- Safety state (Pause All, Safety Lock)
- Backup status
- SSH access status

No secrets are ever printed or transmitted.

---

## 8. Severity Assessment

| Aspect | Severity | Impact |
|---|---|---|
| SSH connectivity | HIGH | Cannot deploy or verify production server without SSH access |
| Server identity | HIGH | Server IP `159.89.102.222` is reachable but identity not verified |
| SSH key authorization | HIGH | Local public key not authorized on server |

---

## 9. Next Steps

| # | Action | Responsible Party |
|---|---|---|
| 1 | Verify server identity (hostname, IP) through hosting provider console | Server operator |
| 2 | Add local public key to `~/.ssh/authorized_keys` on server | Server operator |
| 3 | Test SSH connection from macOS | Developer |
| 4 | Run `scripts/server-diagnostics.sh` over SSH | Developer |
| 5 | Proceed with Phase 8.26 deployment verification | Developer |

---
