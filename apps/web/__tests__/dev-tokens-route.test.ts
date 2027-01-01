// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GET } from "@/app/api/dev-tokens/route";

const SECRET = "test-secret-that-is-at-least-32-bytes-long";

describe("GET /api/dev-tokens", () => {
  beforeEach(() => {
    vi.stubEnv("JWT_SECRET", SECRET);
    vi.stubEnv("NODE_ENV", "development");
    vi.stubEnv("ENABLE_DEV_TOKENS", "1");
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  async function expectBare404() {
    const response = await GET();
    expect(response.status).toBe(404);
    expect(await response.text()).toBe("");
  }

  it("returns 404 when ENABLE_DEV_TOKENS is unset", async () => {
    vi.stubEnv("ENABLE_DEV_TOKENS", undefined);
    await expectBare404();
  });

  it("returns 404 in production even when enabled", async () => {
    vi.stubEnv("NODE_ENV", "production");
    await expectBare404();
  });

  it("does not reveal a missing secret when disabled", async () => {
    vi.stubEnv("ENABLE_DEV_TOKENS", undefined);
    vi.stubEnv("JWT_SECRET", "");
    await expectBare404();
  });

  it("serves tokens when enabled outside production", async () => {
    const response = await GET();
    expect(response.status).toBe(200);
    const { tokens } = (await response.json()) as { tokens: Record<string, string> };
    expect(Object.keys(tokens).sort()).toEqual(["acme", "globex", "initech"]);
  });

  it("mints console tokens", async () => {
    const { tokens } = (await (await GET()).json()) as { tokens: Record<string, string> };
    const audiences = Object.values(tokens).map(
      (token) => JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString()).aud,
    );
    expect(audiences).toEqual(["acp-console", "acp-console", "acp-console"]);
  });

  it("mints every demo tenant into the demo organization", async () => {
    const { tokens } = (await (await GET()).json()) as { tokens: Record<string, string> };
    const claims = Object.entries(tokens).map(([tenant, token]) => {
      const payload = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString());
      return [tenant, payload.org_id, payload.tenant_id];
    });
    expect(claims).toEqual([
      ["acme", "demo", "acme"],
      ["globex", "demo", "globex"],
      ["initech", "demo", "initech"],
    ]);
  });
});
