#!/usr/bin/env node
'use strict';

const { spawn } = require('node:child_process');
const { constants } = require('node:os');
const { version } = require('../package.json');

const command = 'cloudwright-ai-mcp';
const args = ['--isolated', '--from', `${command}==${version}`, command, ...process.argv.slice(2)];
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
