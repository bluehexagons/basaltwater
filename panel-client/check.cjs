'use strict';

// Check a clean compilation so renamed/deleted sources cannot leave stale assets.
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {Script} = require('node:vm');

const root = path.dirname(__dirname);
const assets = 'common/service_tools/panel_assets';
const output = fs.mkdtempSync(path.join(os.tmpdir(), 'panel-check-'));

function files(directory) {
  return fs.readdirSync(directory, {recursive: true, withFileTypes: true})
    .filter(entry => !entry.isDirectory())
    .map(entry => path.relative(directory, path.join(entry.parentPath, entry.name)).split(path.sep).join('/'));
}

try {
  execFileSync(process.execPath, ['node_modules/typescript/bin/tsc', '-p', '.', '--outDir', output],
    {cwd: __dirname, stdio: 'inherit'});
  const built = new Set(files(output));
  const directory = path.join(root, assets);
  const existing = new Set(fs.existsSync(directory) ? files(directory) : []);
  const tracked = new Set(execFileSync('git', ['ls-files', '-z', '--', assets], {cwd: root, encoding: 'utf8'})
    .split('\0').filter(Boolean).map(file => file.slice(assets.length + 1)));
  for (const name of new Set([...built, ...existing, ...tracked])) {
    const file = path.join(root, assets, name);
    const issue = !built.has(name) ? 'orphaned' : !existing.has(name) ? 'missing' :
      !tracked.has(name) ? 'untracked' : !fs.lstatSync(file).isFile() ? 'not a regular file' :
      !fs.readFileSync(path.join(output, name)).equals(fs.readFileSync(file)) ? 'stale' : '';
    if (issue) {
      console.error(`${assets}/${name} is ${issue}. Run make panel-build and review the generated files.`);
      process.exitCode = 1;
      continue;
    }
    // These entry points run as classic scripts. Imports and exports would break them.
    const source = fs.readFileSync(file, 'utf8');
    new Script(source, {filename: name});
    if (/<\/script/i.test(source)) throw Error(`Unsafe inline script terminator in ${name}`);
  }
  if (!process.exitCode) {
    const response = execFileSync('python3', ['-B', '-c',
      'from common.service_tools.web_panel_refresh import SCRIPT; print(SCRIPT, end="")'],
      {cwd: root, encoding: 'utf8'});
    new Script(response, {filename: '/assets/panel-refresh.js'});
    console.log(`Verified ${built.size} panel scripts and the combined response.`);
  }
} catch (error) {
  // The compiler already printed its diagnostics to the terminal.
  if (!error.status || error.stderr !== null) console.error(error.message);
  process.exitCode = 1;
} finally {
  fs.rmSync(output, {recursive: true, force: true});
}
