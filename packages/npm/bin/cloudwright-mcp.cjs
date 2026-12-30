#!/usr/bin/env node
'use strict';

const { spawn } = require('node:child_process');
const { constants } = require('node:os');
const { version, cloudwrightServerVersion } = require('../package.json');

const command = 'cloudwright-ai-mcp';
const forwarded = process.argv.slice(2);
if (forwarded.length === 1 && forwarded[0] === '--launcher-version') {
  console.log(`cloudwright-mcp ${version}\n${command} ${cloudwrightServerVersion}`);
  return;
}
const args = ['--isolated', '--from', `${command}==${cloudwrightServerVersion}`, command, ...forwarded];
const child = spawn('uvx', args, { stdio: 'inherit' });

child.once('error', (error) => {
  if (error.code === 'ENOENT') {
    console.error('cloudwright-mcp could not find uvx. Install uv and add uvx to PATH.');
    console.error('https://docs.astral.sh/uv/getting-started/installation/');
    process.exitCode = 127;
  } else {
    console.error(`cloudwright-mcp could not start uvx: ${error.message}`);
    process.exitCode = 1;
  }
});

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => child.kill(signal));
}

child.once('exit', (code, signal) => {
  process.exitCode = code ?? 128 + (constants.signals[signal] ?? 0);
});
