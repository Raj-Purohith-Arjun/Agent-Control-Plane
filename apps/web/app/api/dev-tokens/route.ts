import crypto from "node:crypto";
import { NextResponse } from "next/server";

const DEMO_ORG = "demo";
const DEMO_TENANTS = ["acme", "globex", "initech"] as const;
const DEFAULT_SCOPES = ["runs:read", "runs:write"];

function b64url(input: string | Buffer): string {
  return Buffer.from(input)
    .toString("base64")
    .replace(/=/g, "")
    .replace(/\+/g, "-")
    .replace(/\//g, "_");
}

function mintHs256(tenantId: string, secret: string, ttlSeconds = 86400): string {
  const now = Math.floor(Date.now() / 1000);
  const header = b64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payload = b64url(
    JSON.stringify({
      aud: "acp-console",
      sub: tenantId,
      org_id: DEMO_ORG,
      tenant_id: tenantId,
      scopes: DEFAULT_SCOPES,
      iat: now,
      exp: now + ttlSeconds,
    }),
  );
  const signingInput = `${header}.${payload}`;
  const sig = b64url(
    crypto.createHmac("sha256", secret).update(signingInput).digest(),
  );
  return `${signingInput}.${sig}`;
}

export async function GET() {
  // Fail closed: anyone who reaches this route gets a working token for every demo tenant.
  if (process.env.ENABLE_DEV_TOKENS !== "1" || process.env.NODE_ENV === "production") {
    return new NextResponse(null, { status: 404 });
  }
  const secret = (process.env.JWT_SECRET ?? "").trim();
  if (!secret) {
    return NextResponse.json(
      { error: "JWT_SECRET is not configured on the web server" },
      { status: 503 },
    );
  }
  const tokens = Object.fromEntries(
    DEMO_TENANTS.map((tenant) => [tenant, mintHs256(tenant, secret)]),
  );
  return NextResponse.json({ tokens });
}
