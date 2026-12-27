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
    // Observe the real renderer imports in a fresh interpreter so adding an
    // entry point doesn't require maintaining a separate manifest here.
    const {responses, loaded, required} = JSON.parse(execFileSync('python3', ['-B', '-c', `
import json
from unittest.mock import patch
from common.service_tools import web_panel_assets
from scripts.check_wheel_artifact import REQUIRED_WHEEL_PATHS

with patch.object(web_panel_assets, "script", wraps=web_panel_assets.script) as loader:
    from common.service_tools import web_panel_refresh, web_panel_ca_ui, web_panel_proxmox_views

print(json.dumps({
    "responses": web_panel_refresh.VERSIONED_SCRIPTS,
    "loaded": [name for call in loader.call_args_list for name in call.args],
    "required": REQUIRED_WHEEL_PATHS,
}))
`], {cwd: root, encoding: 'utf8'}));
    const packaged = required.filter(file => file.startsWith(assets + '/')).map(file => file.slice(assets.length + 1));
    for (const name of new Set([...built, ...packaged])) {
      if (!built.has(name)) throw Error(`Wheel check requires an obsolete panel script: ${name}`);
      if (!loaded.includes(name)) throw Error(`No panel renderer loads ${name}`);
      if (!packaged.includes(name)) throw Error(`Wheel check does not require ${name}`);
    }
    for (const [filename, source] of Object.entries(responses)) new Script(source, {filename});
    console.log(`Verified ${built.size} panel scripts and their combined responses.`);
    execFileSync(process.execPath, ['--test', 'panel.test.cjs'], {cwd: __dirname, stdio: 'inherit'});
  }
} catch (error) {
  // The compiler already printed its diagnostics to the terminal.
  if (!error.status || error.stderr !== null) console.error(error.message);
  process.exitCode = 1;
} finally {
  fs.rmSync(output, {recursive: true, force: true});
}
