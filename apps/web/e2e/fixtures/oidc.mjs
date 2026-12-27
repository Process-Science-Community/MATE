// A stand-in for Keycloak, for `make e2e` only: the lite stack's demo login knows a single
// user, and sharing needs two. It speaks as much OIDC as Auth.js and the API use. The
// authorize page is a list of links, one per user. Tokens are signed with a key made at
// start-up, so nothing it issues is valid anywhere else.
//
//   node e2e/fixtures/oidc.mjs <port>
import { createHash, generateKeyPairSync, randomUUID, sign } from "node:crypto";
import http from "node:http";

const port = Number(process.argv[2]);
const ISSUER = `http://localhost:${port}/realms/flows-funds`;
const ENDPOINT = `${ISSUER}/protocol/openid-connect`;
const USERS = { anna: "Anna Analyst", rob: "Rob Researcher" };
const LIFETIME_S = 3600;

const { publicKey, privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const key = { ...publicKey.export({ format: "jwk" }), kid: "e2e", use: "sig", alg: "RS256" };
const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
function token(claims) {
  const body = `${encode({ alg: "RS256", kid: key.kid, typ: "JWT" })}.${encode(claims)}`;
  return `${body}.${sign("RSA-SHA256", Buffer.from(body), privateKey).toString("base64url")}`;
}

/** Authorization code -> what the authorize request asked for. Each is good for one use. */
const codes = new Map();
const refreshTokens = new Map();

function issue(user, nonce) {
  const iat = Math.floor(Date.now() / 1000);
  const claims = {
    iss: ISSUER,
    sub: `e2e-${user}`,
    iat,
    exp: iat + LIFETIME_S,
    name: USERS[user],
    preferred_username: user,
    email: `${user}@example.org`,
  };
  const refresh_token = randomUUID();
  refreshTokens.set(refresh_token, user);
  return {
    token_type: "Bearer",
    expires_in: LIFETIME_S,
    access_token: token({ ...claims, aud: "flows-funds-api", realm_access: { roles: [] } }),
    id_token: token({ ...claims, aud: "flows-funds-web", nonce }),
    refresh_token,
  };
}

function redeem(form) {
  if (form.get("grant_type") === "refresh_token") {
    const user = refreshTokens.get(form.get("refresh_token"));
    return user ? issue(user) : null;
  }
  const grant = codes.get(form.get("code"));
  codes.delete(form.get("code"));
  const verifier = createHash("sha256").update(form.get("code_verifier") ?? "").digest("base64url");
  return grant && grant.challenge === verifier ? issue(grant.user, grant.nonce) : null;
}

function authorizePage(query) {
  const links = Object.keys(USERS).map((user) => {
    const code = randomUUID();
    codes.set(code, {
      user,
      nonce: query.get("nonce") ?? undefined,
      challenge: query.get("code_challenge"),
    });
    const back = new URL(query.get("redirect_uri"));
    back.searchParams.set("code", code);
    back.searchParams.set("iss", ISSUER);
    if (query.has("state")) back.searchParams.set("state", query.get("state"));
    return `<li><a href="${back.href.replaceAll("&", "&amp;")}">${user}</a></li>`;
  });
  return `<!doctype html><title>Sign in</title><ul>${links.join("")}</ul>`;
}

http
  .createServer(async (req, res) => {
    const url = new URL(req.url, ISSUER);
    let body = "";
    for await (const chunk of req) body += chunk;
    const json = (value, status = 200) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(value));
    };
    switch (url.href.split("?")[0]) {
      case `${ISSUER}/.well-known/openid-configuration`:
        return json({
          issuer: ISSUER,
          authorization_endpoint: `${ENDPOINT}/auth`,
          token_endpoint: `${ENDPOINT}/token`,
          userinfo_endpoint: `${ENDPOINT}/userinfo`,
          jwks_uri: `${ENDPOINT}/certs`,
          response_types_supported: ["code"],
          subject_types_supported: ["public"],
          id_token_signing_alg_values_supported: ["RS256"],
          code_challenge_methods_supported: ["S256"],
        });
      case `${ENDPOINT}/certs`:
        return json({ keys: [key] });
      case `${ENDPOINT}/auth`:
        res.writeHead(200, { "Content-Type": "text/html" });
        return res.end(authorizePage(url.searchParams));
      case `${ENDPOINT}/token`: {
        const issued = redeem(new URLSearchParams(body));
        return issued ? json(issued) : json({ error: "invalid_grant" }, 400);
      }
      case `${ENDPOINT}/logout`:
        refreshTokens.delete(new URLSearchParams(body).get("refresh_token"));
        res.writeHead(204);
        return res.end();
      default:
        return json({ error: "not_found" }, 404);
    }
  })
  .listen(port, "127.0.0.1", () => console.log(`e2e sign-in on ${ISSUER}`));
