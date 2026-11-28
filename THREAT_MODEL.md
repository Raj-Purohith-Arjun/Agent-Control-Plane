# Threat Model — Sandbox & Tool Execution

This document scopes the security boundaries of `apps/sandbox` and the worker tool layer honestly.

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
