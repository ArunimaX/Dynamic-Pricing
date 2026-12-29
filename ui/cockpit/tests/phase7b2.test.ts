import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildMsalConfiguration,
  isSameBackendTarget,
  parseBackendAuthBootstrap,
  resolveFrontendAuthConfig,
  validateAuthModeAlignment,
} from "../src/auth/authConfig.ts";

test("7B-2: resolves demo mode cleanly without Entra ID settings", () => {
  const cfg = resolveFrontendAuthConfig({ VITE_AUTH_MODE: "demo" });
  assert.equal(cfg.configuredMode, "demo");
  assert.equal(cfg.configError, null);
});

test("7B-2: resolves deny mode cleanly without Entra ID settings", () => {
  const cfg = resolveFrontendAuthConfig({ VITE_AUTH_MODE: "deny" });
  assert.equal(cfg.configuredMode, "deny");
  assert.equal(cfg.configError, null);
});

test("7B-2: rejects invalid VITE_AUTH_MODE and incomplete OIDC config", () => {
  const bad = resolveFrontendAuthConfig({ VITE_AUTH_MODE: "bypass" });
  assert.match(bad.configError ?? "", /Invalid VITE_AUTH_MODE/);

  const inc = resolveFrontendAuthConfig({ VITE_AUTH_MODE: "oidc", VITE_ENTRA_CLIENT_ID: "abc" });
  assert.match(inc.configError ?? "", /Incomplete OIDC/);
  assert.match(inc.configError ?? "", /VITE_ENTRA_TENANT_ID/);
  assert.match(inc.configError ?? "", /VITE_ENTRA_API_SCOPE/);
});

test("7B-2: builds PKCE tenant-specific MSAL config using sessionStorage cache", () => {
  const cfg = resolveFrontendAuthConfig({
    VITE_AUTH_MODE: "oidc",
    VITE_ENTRA_CLIENT_ID: "client-123",
    VITE_ENTRA_TENANT_ID: "tenant-456",
    VITE_ENTRA_API_SCOPE: "api://uc4/access_as_user",
    VITE_ENTRA_REDIRECT_URI: "https://cockpit.example.com",
  });
  assert.equal(cfg.configError, null);
  const msalCfg = buildMsalConfiguration(cfg);
  assert.equal(msalCfg.auth.authority, "https://login.microsoftonline.com/tenant-456");
  assert.equal(msalCfg.auth.redirectUri, "https://cockpit.example.com");
  assert.equal(msalCfg.cache.cacheLocation, "sessionStorage");
  assert.equal(msalCfg.cache.storeAuthStateInCookie, false);
});

test("7B-2: parseBackendAuthBootstrap validates demo allowlist and hides it in oidc/deny", () => {
  const demo = parseBackendAuthBootstrap({
    auth_mode: "demo",
    available_demo_principals: ["demo.pricing.manager", "demo.viewer"],
  });
  assert.equal(demo.valid, true);
  assert.deepEqual(demo.config?.available_demo_principals, ["demo.pricing.manager", "demo.viewer"]);

  const demoMissing = parseBackendAuthBootstrap({ auth_mode: "demo" });
  assert.equal(demoMissing.valid, false);

  const demoEmpty = parseBackendAuthBootstrap({ auth_mode: "demo", available_demo_principals: [] });
  assert.equal(demoEmpty.valid, false);

  const oidc = parseBackendAuthBootstrap({ auth_mode: "oidc" });
  assert.equal(oidc.valid, true);
  assert.equal(oidc.config?.auth_mode, "oidc");

  const deny = parseBackendAuthBootstrap({ auth_mode: "deny" });
  assert.equal(deny.valid, true);
  assert.equal(deny.config?.auth_mode, "deny");
});

test("7B-2: validateAuthModeAlignment blocks mode mismatch without silent fallback", () => {
  assert.equal(validateAuthModeAlignment(null, "demo"), null);
  assert.equal(validateAuthModeAlignment("demo", "demo"), null);
  assert.match(validateAuthModeAlignment("oidc", "demo") ?? "", /mismatch/i);
  assert.match(validateAuthModeAlignment("demo", "oidc") ?? "", /mismatch/i);
});

test("7B-2: isSameBackendTarget blocks Bearer token attachment to third-party origins", () => {
  assert.equal(isSameBackendTarget("/api/me", ""), true);
  assert.equal(isSameBackendTarget("https://api.example.com/api/me", "https://api.example.com"), true);
  assert.equal(isSameBackendTarget("https://evil.example.com/api/me", "https://api.example.com"), false);
  assert.equal(isSameBackendTarget("//evil.example.com/api/me", "https://api.example.com"), false);
});
