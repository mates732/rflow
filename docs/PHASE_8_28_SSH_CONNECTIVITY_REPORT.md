# R FLOW — Phase 8.28: SSH Connectivity Report

**Repository:** R FLOW (sellbird)
**Phase:** 8.28 — Production Server Provisioning & Deployment Verification
**Sub-phase:** SSH Connectivity & Real Server Access
**Status:** Complete

---

## Executive Summary

Phase 8.28 attempted to establish SSH connectivity to the production server
(recepce.tech / rflow-server) from this macOS development environment.

**Result: SSH CONNECTIVITY FAILED**

The server at IP address `159.89.102.222` is reachable on port 22, but SSH
public key authentication is rejected. The local SSH key
(`~/.ssh/id_ed25519.pub`) is not authorized on the server. No operator
credentials, private keys, or passwords were requested, provided, or used.

No server was accessed. No deployment was performed. No server configuration
was modified.

---

## 2. Infrastructure Discovery

### Local Environment

| Attribute | Value |
|---|---|
| Operating System | macOS 27.0.0 (Darwin) |
| Architecture | arm64 (Apple Silicon) |
| SSH client | OpenSSH (system) |
| SSH key | `~/.ssh/id_ed25519` (ED25519) |
| SSH config file | Not present |
| SSH agent keys | None loaded |

### Known Hosts (from `~/.ssh/known_hosts`)

| Host | Key Type | Status |
|---|---|---|
| a.pinggy.io:443 | ssh-rsa | Present |
| 157.230.18.18 | ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp256 | Present (connection timed out) |
| 159.89.102.222 | ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp256 | Present (connection refused public key) |
| github.com:22 | ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp256 | Present |
| 172.20.10.2 | ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp256 | Present |

### Repository References to Server

| Reference | File | Line | Status |
|---|---|---|---|
| `rflow-server` | docs/REAL_SERVER_INFRASTRUCTURE_INVENTORY.md | Line 31 | Documented, not verified |
| `rflowadmin` | docs/REAL_SERVER_INFRASTRUCTURE_INVENTORY.md | Line 33 | Documented, not verified |
| `rflow-server` | docs/PHASE_8_27_REAL_SERVER_REPORT.md | Line 43 | Documented, not verified |
| `rflowadmin` | docs/PHASE_8_27_REAL_SERVER_REPORT.md | Line 44 | Documented, not verified |
| `<server-ip>` | docs/PRODUCTION_OPERATIONS_RUNBOOK.md | Lines 20, 172 | Placeholder only |
| `<server-ip>` | docs/DATABASE_RESTORE_REHEARSAL_REPORT.md | Line 260 | Placeholder only |
| `<server-ip>` | docs/BACKUP_AND_RECOVERY_RUNBOOK.md | Line 164 | Placeholder only |
| `<server-ip>` | docs/PRODUCTION_ENVIRONMENT_CHECKLIST.md | Line 97 | Placeholder only |

No actual server IP address, hostname, or SSH alias is stored in the repository.

---

## 3. SSH Connectivity Test Results

### Target: `rflow-server` (hostname)

| Test | Result |
|---|---|
| DNS resolution | FAILED — "nodename nor servname provided" |
| TCP port 22 | Not tested (DNS resolution failed first) |
| SSH authentication | Not attempted |

### Target: `157.230.18.18` (from known_hosts)

| Test | Result |
|---|---|
| TCP port 22 | FAILED — Connection timed out |
| SSH authentication | Not attempted |

### Target: `159.89.102.222` (from known_hosts)

| Test | Result |
|---|---|
| TCP port 22 | OPEN — SSH service is listening |
| SSH key authentication | FAILED — "Permission denied (publickey)" |
| Users tested | `rflowadmin`, `sellbird`, `matyas` |
| Reason | Local public key (`~/.ssh/id_ed25519.pub`) is not in any user's `authorized_keys` on the server |

**Conclusion:** The server at `159.89.102.222` is reachable on port 22, but the local SSH key is not authorized. Connection cannot proceed without operator adding the local public key to the server's `authorized_keys`.

---

## 4. SSH Public Key (for operator reference)

The following is the **public key** only. It contains no secret material and can be safely shared with the server operator to add to `~/.ssh/authorized_keys` on the server.

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMmrsoZjCU/jS318kRzMjM3pXqA65aYFaPTox8J9BNX+ vojanmatyas@gmail.com
```

**Do not** request or transmit the private key (`~/.ssh/id_ed25519`).

---

## 5. Operator Instructions

To establish SSH access from this macOS development machine to the production server:

### Step 1: Obtain the server IP address

Ask the server administrator for the IP address of `rflow-server`. The repository does not contain it (only `<server-ip>` placeholders exist).

### Step 2: Add your public key to the server

Ask the server administrator to add the following line to `~/.ssh/authorized_keys` on the server for the appropriate user account (e.g., `rflowadmin`, `sellbird`, or `matyas`):

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMmrsoZjCU/jS318kRzMjM3pXqA65aYFaPTox8J9BNX+ vojanmatyas@gmail.com
```

### Step 3: Test the connection

From this macOS machine:

```bash
ssh -o ConnectTimeout=10 rflowadmin@<server-ip>
```

Replace `<server-ip>` with the actual server IP address.

### Step 4: Verify SSH key fingerprint

Before adding the key, verify the server's host key fingerprint. Ask the server administrator for the expected fingerprint, or retrieve it on first connect (you will see a prompt asking to confirm the fingerprint). Compare it against a known-good value provided by the server administrator.

---

## 6. Severity Assessment

| Aspect | Severity | Impact |
|---|---|---|
| SSH connectivity | HIGH | Cannot deploy or verify production server without SSH access |
| Server IP address | HIGH | Not documented in repository; must be obtained from operator |
| SSH key authorization | HIGH | Local public key not authorized on server |

---

## 7. Next Steps

1. **Operator:** Add the public key above to `~/.ssh/authorized_keys` on the production server.
2. **Operator:** Provide the server IP address.
3. **Developer:** Test SSH connection using `ssh rflowadmin@<server-ip>`.
4. **Developer:** Run `scripts/server-diagnostics.sh` over SSH for remote diagnostics.
5. **Developer:** Proceed with Phase 8.26 deployment verification once SSH access is established.

---
