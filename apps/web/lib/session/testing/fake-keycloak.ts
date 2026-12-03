/**
 * A local stand-in for Keycloak's token endpoint (`refresh_token` grant only), as
 * the W2 refresh tests need it: refresh tokens are single-use (realm
 * `revokeRefreshToken=true`, no reuse window), so redeeming one twice answers
 * `invalid_grant` just like the real server. `mode` scripts outages.
 */
import { randomBytes } from "node:crypto";
import http from "node:http";
import type { AddressInfo } from "node:net";

export type FakeKeycloakMode =
  | "ok"
  | "unavailable" // 503 with an HTML body, like a restarting pod behind a proxy
  | "hang" // accepts the request and never answers
  | "reject"; // invalid_grant for every refresh token

export class FakeKeycloak {
  mode: FakeKeycloakMode = "ok";
  /** Every `refresh_token` grant received, in order. */
  readonly calls: string[] = [];
  /** Runs when a grant arrives, before the answer is sent (e.g. to cut the DB). */
  onGrant: (() => void | Promise<void>) | null = null;
  private readonly valid = new Set<string>();
  private readonly server: http.Server;
  private readonly hanging = new Set<http.ServerResponse>();
  private seq = 0;

  private constructor() {
    this.server = http.createServer((req, res) => {
      let body = "";
      req.on("data", (chunk: Buffer) => (body += chunk.toString()));
      req.on("end", () => void this.handle(new URLSearchParams(body), res));
    });
  }

  static async start(): Promise<FakeKeycloak> {
    const kc = new FakeKeycloak();
    await new Promise<void>((resolve) => kc.server.listen(0, "127.0.0.1", resolve));
    return kc;
  }

  get tokenUrl(): string {
    const { port } = this.server.address() as AddressInfo;
    return `http://127.0.0.1:${port}/realms/test/protocol/openid-connect/token`;
  }

  /** A refresh token the fake will honour once (what a sign-in would have issued). */
  issueRefreshToken(): string {
    const rt = `RT-${randomBytes(6).toString("hex")}`;
    this.valid.add(rt);
    return rt;
  }

  private async handle(form: URLSearchParams, res: http.ServerResponse): Promise<void> {
    const rt = form.get("refresh_token") ?? "";
    this.calls.push(rt);
    await this.onGrant?.();
    const json = (status: number, payload: unknown) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(payload));
    };
    if (this.mode === "hang") {
      this.hanging.add(res);
      return;
    }
    if (this.mode === "unavailable") {
      res.writeHead(503, { "Content-Type": "text/html" });
      res.end("<html><body>503 Service Unavailable</body></html>");
      return;
    }
    if (this.mode === "reject" || !this.valid.delete(rt)) {
      json(400, { error: "invalid_grant", error_description: "Token is not active" });
      return;
    }
    const n = ++this.seq;
    json(200, {
      access_token: `AT-${n}`,
      refresh_token: this.issueRefreshToken(),
      expires_in: 900,
      token_type: "Bearer",
    });
  }

  async close(): Promise<void> {
    for (const res of this.hanging) res.destroy();
    this.server.closeAllConnections();
    await new Promise<void>((resolve) => this.server.close(() => resolve()));
  }
}
