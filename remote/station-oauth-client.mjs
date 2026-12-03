#!/usr/bin/env node

import {
  createPrivateKey,
  generateKeyPairSync,
  randomUUID,
  sign,
} from 'node:crypto';
import {
  chmodSync,
  linkSync,
  mkdirSync,
  readFileSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { dirname, resolve } from 'node:path';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const ASSERTION_TYPE = 'urn:ietf:params:oauth:client-assertion-type:jwt-bearer';

function fail(message) {
  process.stderr.write(`${message}\n`);
  process.exit(1);
}

function requireUuid(value, name) {
  if (!UUID_RE.test(value ?? '')) fail(`${name} must be a UUID`);
  return value.toLowerCase();
}

function requireIssuer(value) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    fail('issuer URL is invalid');
  }
  if (parsed.protocol !== 'https:' || parsed.username || parsed.password || parsed.search || parsed.hash) {
    fail('issuer URL must be HTTPS without credentials, query, or fragment');
  }
  return parsed.toString().replace(/\/+$/, '');
}

function loadState(statePath) {
  const absolute = resolve(statePath);
  let state;
  try {
    state = JSON.parse(readFileSync(absolute, 'utf8'));
  } catch {
    fail(`Could not read station state: ${absolute}`);
  }
  const exactKeys = ['issuer_url', 'app_uuid', 'machine_uuid', 'private_key_jwk', 'public_key_jwk'];
  if (!state || typeof state !== 'object' || exactKeys.some((key) => !(key in state))) {
    fail('Station state is invalid');
  }
  state.issuer_url = requireIssuer(state.issuer_url);
  state.app_uuid = requireUuid(state.app_uuid, 'app_uuid');
  state.machine_uuid = requireUuid(state.machine_uuid, 'machine_uuid');
  for (const key of ['private_key_jwk', 'public_key_jwk']) {
    const jwk = state[key];
    if (!jwk || jwk.kty !== 'EC' || jwk.crv !== 'P-256' || jwk.alg !== 'ES256') {
      fail(`Station ${key} is invalid`);
    }
  }
  chmodSync(absolute, 0o600);
  return { absolute, state };
}

function saveStateExclusive(statePath, state) {
  const absolute = resolve(statePath);
  mkdirSync(dirname(absolute), { recursive: true, mode: 0o700 });
  const temporary = resolve(dirname(absolute), `.${randomUUID()}.tmp`);
  writeFileSync(temporary, `${JSON.stringify(state, null, 2)}\n`, {
    encoding: 'utf8',
    mode: 0o600,
    flag: 'wx',
  });
  let destinationExists = false;
  try {
    linkSync(temporary, absolute);
  } catch (error) {
    if (error?.code === 'EEXIST') destinationExists = true;
    else throw error;
  } finally {
    unlinkSync(temporary);
  }
  if (destinationExists) fail(`Refusing to replace existing station state: ${absolute}`);
  chmodSync(absolute, 0o600);
}

function base64url(value) {
  return Buffer.from(value).toString('base64url');
}

function createAssertion(state) {
  const now = Math.floor(Date.now() / 1000);
  const subject = `machine:${state.machine_uuid}`;
  const encodedHeader = base64url(JSON.stringify({ alg: 'ES256', typ: 'JWT' }));
  const encodedPayload = base64url(JSON.stringify({
    iss: subject,
    sub: subject,
    aud: `${state.issuer_url}/token`,
    iat: now,
    exp: now + 300,
    jti: randomUUID(),
  }));
  const signingInput = `${encodedHeader}.${encodedPayload}`;
  const signature = sign('sha256', Buffer.from(signingInput), {
    key: createPrivateKey({ key: state.private_key_jwk, format: 'jwk' }),
    dsaEncoding: 'ieee-p1363',
  });
  return `${signingInput}.${signature.toString('base64url')}`;
}

async function readSecretFromStdin() {
  if (process.stdin.isTTY) fail('Enrollment token must be piped through stdin');
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(Buffer.from(chunk));
  const token = Buffer.concat(chunks).toString('utf8').trim();
  if (token.length < 32) fail('Enrollment token is missing or invalid');
  return token;
}

async function requestJson(url, options) {
  let response;
  try {
    response = await fetch(url, { ...options, redirect: 'error' });
  } catch {
    fail(`OAuth request failed: ${new URL(url).origin}`);
  }
  if (!response.ok) fail(`OAuth request failed with HTTP ${response.status}`);
  try {
    return await response.json();
  } catch {
    fail('OAuth response was not valid JSON');
  }
}

const [command, ...args] = process.argv.slice(2);

if (command === 'init') {
  const [issuerUrl, appUuid, machineUuid, statePath] = args;
  if (!statePath) fail('Usage: station-oauth-client.mjs init <issuer> <app-uuid> <machine-uuid> <state-file>');
  const { privateKey, publicKey } = generateKeyPairSync('ec', { namedCurve: 'prime256v1' });
  const kid = randomUUID();
  const state = {
    issuer_url: requireIssuer(issuerUrl),
    app_uuid: requireUuid(appUuid, 'app_uuid'),
    machine_uuid: requireUuid(machineUuid, 'machine_uuid'),
    private_key_jwk: { ...privateKey.export({ format: 'jwk' }), alg: 'ES256', use: 'sig', kid },
    public_key_jwk: { ...publicKey.export({ format: 'jwk' }), alg: 'ES256', use: 'sig', kid },
  };
  saveStateExclusive(statePath, state);
  process.stdout.write(`Created fixed-station identity ${state.machine_uuid}\n`);
} else if (command === 'enroll') {
  const { state } = loadState(args[0]);
  const enrollmentToken = await readSecretFromStdin();
  await requestJson(`${state.issuer_url}/enroll`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      enrollment_token: enrollmentToken,
      app_uuid: state.app_uuid,
      machine_uuid: state.machine_uuid,
      public_key_jwk: state.public_key_jwk,
    }),
  });
  process.stdout.write(`Enrolled fixed-station identity ${state.machine_uuid}\n`);
} else if (command === 'token') {
  const { state } = loadState(args[0]);
  const body = await requestJson(`${state.issuer_url}/token`, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      grant_type: 'client_credentials',
      client_assertion_type: ASSERTION_TYPE,
      client_assertion: createAssertion(state),
    }),
  });
  if (typeof body.access_token !== 'string' || body.access_token.length < 32) {
    fail('OAuth token response did not contain an access token');
  }
  process.stdout.write(`${body.access_token}\n`);
} else if (command === 'registration') {
  const { state } = loadState(args[0]);
  process.stdout.write(`${JSON.stringify({
    machine_id: state.machine_uuid,
    app_id: state.app_uuid,
  })}\n`);
} else {
  fail([
    'Usage:',
    '  station-oauth-client.mjs init <issuer> <app-uuid> <machine-uuid> <state-file>',
    '  station-oauth-client.mjs enroll <state-file> < <enrollment-token-file>',
    '  station-oauth-client.mjs token <state-file>',
    '  station-oauth-client.mjs registration <state-file>',
  ].join('\n'));
}
