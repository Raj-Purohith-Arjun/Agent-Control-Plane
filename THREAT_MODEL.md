# Threat Model — Sandbox, Tool Execution, Event Log, Organizations & Credentials

This document scopes the security boundaries of `apps/sandbox`, the worker tool layer, the replay event log, organization isolation and API credentials honestly.

## 1. What the sandbox boundary stops

Each untrusted Python invocation runs in a throwaway Docker container with:

```text
docker run --rm --name <id> --runtime <runc|runsc> \
  --network none --read-only --user 65534:65534 \
  --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 64 --memory 256m --cpus 0.5 \
  --tmpfs /tmp:size=16m,noexec
```

- **Network exfiltration & lateral movement:** `--network none` removes all non-loopback network interfaces, preventing outbound HTTP, DNS tunneling, and cloud metadata (`169.254.169.254`) access from sandboxed code.
- **Persistent filesystem tampering:** `--read-only` mounts the root filesystem read-only; `--tmpfs /tmp:size=16m,noexec` caps scratch space and blocks executing dropped binaries.
- **Privilege escalation:** `--user 65534:65534` (nobody), `--cap-drop ALL`, and `--security-opt no-new-privileges` block setuid/capability escalation.
- **Resource exhaustion:** `--pids-limit 64` stops fork bombs; `--memory 256m` and `--cpus 0.5` bound memory/CPU; wall-clock timeout kills and force-removes (`docker rm -f`) infinite loops; output capture is byte-capped (`16 KiB` default).

## 2. What `runc` does NOT stop (and why `runsc` exists)

- `SANDBOX_RUNTIME=runc` (default for local dev/CI) shares the host Linux kernel across containers. A kernel syscall vulnerability or cgroup/procfs side-channel in `runc` can escape to the host.
- **Production / genuinely untrusted multi-tenant code** MUST set `SANDBOX_RUNTIME=runsc` (gVisor), which intercepts guest syscalls in a user-space kernel. Plain `runc` is the minimum floor, not a strong multi-tenant isolation boundary.

## 3. Why no secrets are mounted or injected

- Sandbox containers receive **no** host bind-mounts, **no** Docker socket, and **no** host environment variables (`LLM_PROVIDER`, `*_API_KEY`, `JWT_SECRET`, `REDIS_URL`).
- Only `PATH` is passed to the `docker` CLI subprocess itself; the container starts with an empty secret surface so even a container compromise yields zero credentials.

## 4. Egress policy

- **Inside `apps/sandbox`:** zero network egress (`--network none`).
- **Outside `apps/sandbox` (`http_get` tool):** enforces `http`/`https` schemes, an explicit `allowed_hosts` allowlist, resolved-IP checks blocking loopback, private, link-local (`169.254.0.0/16`), multicast, reserved, and unspecified ranges, and `follow_redirects=False` (rejecting 3xx responses). Note: DNS rebinding between validation and TCP connect is mitigated at the network layer in production via an egress proxy.

## 5. Graceful degradation without a Docker socket

- In environments without a Docker daemon/socket (e.g. free-tier PaaS hosts), `run_python_sandbox` returns `SandboxResult(ok=False, error="sandbox unavailable: ...")` and `SandboxPythonTool` surfaces a typed `ToolResult(ok=False)` (`tool.error` event) so the agent run completes cleanly instead of crashing the worker.

## 6. Event-log integrity: what replay can and cannot detect

Each event stores `event_hash = SHA-256(seq, type, canonical payload, prev_hash)`. `POST /v1/runs/{id}/replay` checks this chain, validates each payload against its event type, then re-executes the run and compares the result.

- **The hash is unkeyed**, and **the head hash is not anchored outside the stream**. Anyone with Redis write access can rewrite the whole stream or any suffix of it, or truncate its tail, and produce a valid chain.
- **Detected (HTTP 409):** an empty or missing stream, malformed events, payloads that do not match their event type, sequence gaps, and edits that don't recompute hashes (to `seq`, `type`, `payload` or the hash links).
- **What re-execution adds:** replay rejects a log that disagrees with the re-executed trajectory or with the stored status, halt reason, step or token count. A consistent forgery (for example altered model text or side-effecting tool results, which are read from the log) can still report `matched: true`.
- **Not covered by the hash:** `ts`, `run_id` and `tenant_id`. A changed but valid timestamp is not detected.

The chain detects corruption and edits that don't recompute hashes. It is **not** proof of authenticity against an attacker who can write to Redis. See [ADR 0005](docs/adr/0005-unkeyed-event-hash-chain.md) for why this is accepted and how to upgrade it.

## 7. Cross-organization isolation

| Threat | Control | Not covered |
| --- | --- | --- |
| A caller in one organization reads, lists, streams, replays or cancels a run of another, for example by using the same `tenant_id` or a known `run_id` | `org_id` comes only from a verified credential (a signed JWT claim or an organization API key), and a request without a valid one gets 401. Every Redis key starts with `acp:{<org_id>}:t:<tenant_id>:`, so the other organization's run is not found and returns 404, which does not reveal that it exists | Anyone holding `JWT_SECRET` can mint a token for any organization, and anyone with Redis access can read all of them. |
| A run overwrites the file of another run, tenant or organization through `write_file` (fixed; before, each worker had one shared folder) | `write_file` works only inside `<workspace_root>/<org_id>/<tenant_id>/<run_id>/`, created on first use. Absolute paths, `..`, symlinks that leave that folder and a symlinked folder are rejected. On a case-insensitive disk, an id that differs only in case from an existing folder is refused | The folders are separated by path checks, not by the operating system (see the next row). Nothing deletes old run folders or limits their size |
| A symlink is swapped into the path after `resolve_in_workspace` checks it and before `write_file` writes, so the write lands outside the run's folder (check-then-write race) | None; accepted as low risk. Only `write_file` writes in that folder, and no tool can create a symlink, so an attacker would first need another process with write access to the workspace | The race itself is open. Revisit it before any other tool or process can write to the workspace |

See [ADR 0006](docs/adr/0006-organization-level-and-hash-tagged-keyspace.md) for the key format. `apps/worker/tests/test_org_isolation.py` checks this with three organizations that use the same tenant names.

## 8. Credentials

| Threat | Control | Not covered |
| --- | --- | --- |
| **Organization key theft:** someone obtains an `acp_sk_...` key from an organization's backend, or tries to recover one from Redis | Only the SHA-256 of a key with 32 random bytes is stored, so reading Redis does not reveal a usable key. The key is printed once and never logged. `scripts/org_key.py revoke` takes effect on the next request | Until it is revoked, a stolen key reads, creates and cancels runs for every customer of that organization. Keys do not expire, and their use is not recorded, so theft is not detected. Revoking a key does not cancel runs it created or their run tokens. Anyone who can write to Redis can add a key |
| **Run token theft:** an agent leaks its token, for example through a prompt injection | It reaches one run, and in this phase can only read it. It expires at creation + `max_wall_clock_s` + 300 s, and stops working (409) when the run ends. Its `jti` must match the one stored with the run | Until then the thief can read the run, including its prompt. There is no way to revoke one token except cancelling its run. `max_wall_clock_s` has no upper limit, so a caller can ask for a long-lived token |
| **Token-type confusion:** a credential is used on a route meant for another type, for example a run token on a console route | Each route accepts one type. JWTs must carry exactly one audience, `acp-console` or `acp-run`; organization keys are not JWTs. All six mix-ups return 401 and are tested in `apps/api/tests/test_credential_confusion.py` | Both JWT types are signed with `JWT_SECRET`, so anyone holding it can mint a console token for any customer. A run token also needs the stored `jti` |

See [ADR 0007](docs/adr/0007-credentials-and-provider-key-custody.md) for the design.
