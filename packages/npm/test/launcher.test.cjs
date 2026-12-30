'use strict';

const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { mkdtempSync, rmSync, writeFileSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { test } = require('node:test');
const { version } = require('../package.json');
const { version: serverVersion } = require('../../../server.json');

const launcher = join(__dirname, '../bin/cloudwright-mcp.cjs');
const skipUnixStub = process.platform === 'win32';

function run(t, script, args = [], input = '') {
  const path = mkdtempSync(join(tmpdir(), 'cloudwright-npm-'));
  t.after(() => rmSync(path, { recursive: true, force: true }));
  if (script) {
    writeFileSync(join(path, 'uvx'), '#!/bin/sh\n' + script, { mode: 0o755 });
  }
  return spawnSync(process.execPath, [launcher, ...args], {
    encoding: 'utf8',
    env: { ...process.env, PATH: path },
    input,
    timeout: 5000,
  });
}

test('reports the launcher and pinned server versions without uvx', (t) => {
  const result = run(t, null, ['--launcher-version']);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, `cloudwright-mcp ${version}\ncloudwright-ai-mcp ${serverVersion}\n`);
  assert.equal(result.stderr, '');
});

test('uses the registered PyPI release and forwards server arguments and stdin', { skip: skipUnixStub }, (t) => {
  const args = ['--tools', 'review', 'literal ; argument'];
  const result = run(t, 'printf "%s\\n" "$@"; IFS= read -r line; printf "%s\\n" "$line"', args, 'mcp input\n');
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(result.stdout.trimEnd().split('\n'), [
    '--isolated', '--from', `cloudwright-ai-mcp==${serverVersion}`, 'cloudwright-ai-mcp', ...args, 'mcp input',
  ]);
  assert.equal(result.stderr, '');
});

test('keeps error messages on stderr and returns the server exit status', { skip: skipUnixStub }, (t) => {
  const result = run(t, 'printf "server error\\n" >&2; exit 17');
  assert.equal(result.status, 17);
  assert.equal(result.stderr, 'server error\n');
  assert.equal(result.stdout, '');
});

test('reports missing uvx without writing to MCP stdout', (t) => {
  const result = run(t);
  assert.equal(result.status, 127);
  assert.match(result.stderr, /Install uv and add uvx to PATH/);
  assert.equal(result.stdout, '');
});
