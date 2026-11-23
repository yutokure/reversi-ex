const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const COMMIT = '465c38e74a9cd9450c31bc2f9a09e75082e7ff6f';
const MANIFEST = 'dungeontypes/manifest.json.js';
const INVENTORY = path.join(__dirname, '..', 'docs', 'dungeon-generators.json');

function referenceGit(checkout, ...args) {
  return execFileSync('git', ['--no-replace-objects', '-C', checkout, ...args], {
    encoding: 'utf8',
    maxBuffer: 8 * 1024 * 1024,
    timeout: 10_000,
  });
}

function sourceBetween(source, start, end) {
  const from = source.indexOf(`\n${start}`);
  assert.notEqual(from, -1, `Missing source marker: ${start}`);
  const to = source.indexOf(`\n${end}`, from + 1);
  assert.notEqual(to, -1, `Missing source marker after ${start}: ${end}`);
  return source.slice(from + 1, to);
}

function inventory(checkout) {
  assert.equal(referenceGit(checkout, 'rev-parse', 'HEAD').trim(), COMMIT, 'Wrong reference HEAD');
  const readSource = (file) => referenceGit(checkout, 'cat-file', 'blob', `${COMMIT}:${file}`);
  const main = readSource('main.js').replace(/\r\n/g, '\n');
  const context = vm.createContext(Object.create(null), {
    codeGeneration: { strings: false, wasm: false },
  });
  const run = (source, filename = 'inventory') => vm.runInContext(source, context, {
    filename,
    timeout: 2_000,
  });

  run(`
    const window = globalThis;
    let sourcePath;
    let declaredCount = 0;
    const registrations = [];
    const DungeonGenRegistry = new class extends Map {
      set(id, def) {
        super.set(id, def);
        registrations.push({
          id,
          sourcePath,
          addonId: def.source,
          normalMixed: def.mixin?.normalMixed ?? null,
          registrationOrder: registrations.length + 1,
        });
        return this;
      }
    };
    const FixedMapRegistry = new Map();
    const generatorHazardFlags = new Map();
    const currentGeneratorHazards = { generatorId: null };
    const currentMode = 'normal';
    const blockDimState = null;

    // UI and unrelated registries are outside this registration-only run.
    function populateBdimRandomTypeSelect() {}
    function mergeBlocksIntoTables() {}
    function registerAddonStructures() {}
    function updateDungeonTypeOverlay() {}
    function refreshBlockDimLocaleSensitiveUi() {}
    function safeAchievementRefresh() {}
    const console = {
      log() {},
      warn(...args) { throw new Error(args.join(' ')); },
      error(...args) { throw new Error(args.join(' ')); },
    };
  `);

  // Run the upstream registration and fixed-floor normalization code from Git.
  for (const name of [
    'parseBossFloors', 'setGeneratorHazardFlags', 'decodeFixedMapChar',
    'normalizeGeneratorFloors', 'registerAddonGenerators',
  ]) {
    run(`${sourceBetween(main, `function ${name}(`, '}')}\n}`, 'main.js');
  }
  run(`${sourceBetween(main, 'window.registerDungeonAddon =', '};')}\n};`, 'main.js');
  run(`
    const originalRegisterDungeonAddon = window.registerDungeonAddon;
    window.registerDungeonAddon = (def) => {
      if (Array.isArray(def?.generators)) declaredCount += def.generators.length;
      originalRegisterDungeonAddon(def);
    };
  `);

  // Return the exact ordered ticket pool just before the upstream random draw.
  const mixed = sourceBetween(main, 'function generateMixedType(', '    const selectedType =');
  run(`${mixed}\n    return types;\n}`, 'main.js');
  const standardIds = new Set(run('generateMixedType()'));
  assert.equal(standardIds.size, 13);

  run(readSource(MANIFEST), MANIFEST);
  const manifest = JSON.parse(run('JSON.stringify(window.DUNGEONTYPE_MANIFEST)'));
  assert.equal(manifest.length, 62);
  assert.equal(new Set(manifest.map(({ entry }) => entry)).size, manifest.length);

  const manifestEntries = manifest.map(({ id, entry }) => {
    assert.match(entry, /^dungeontypes\/[A-Za-z0-9_-]+\.js$/);
    const before = run('declaredCount');
    run(`sourcePath = ${JSON.stringify(entry)};`, MANIFEST);
    run(readSource(entry), entry);
    const definitions = run('declaredCount') - before;
    assert.ok(definitions > 0, `No generator definitions in ${entry}`);
    return { id, sourcePath: entry, definitions };
  });

  const registrations = JSON.parse(run('JSON.stringify(registrations)'));
  assert.equal(run('declaredCount'), 447);
  assert.equal(registrations.length, 447);
  const histories = new Map();
  for (const { id, ...registration } of registrations) {
    if (!histories.has(id)) histories.set(id, []);
    histories.get(id).push(registration);
  }
  assert.equal(histories.size, 443);
  assert.equal(run('DungeonGenRegistry.size'), histories.size);
  assert.ok([...standardIds].every((id) => !histories.has(id)), 'Standard/add-on ID collision');

  const mixedTickets = run('generateMixedType()');
  const ticketCounts = new Map();
  for (const id of mixedTickets) {
    ticketCounts.set(id, (ticketCounts.get(id) ?? 0) + 1);
  }
  assert.equal(ticketCounts.size, standardIds.size + histories.size);
  const candidates = Array.from(ticketCounts, ([id, tickets]) => {
    const winner = histories.get(id)?.at(-1);
    if (!winner) {
      assert.ok(standardIds.has(id));
      return { id, tickets, sourcePath: 'main.js' };
    }
    const { sourcePath, addonId, normalMixed } = winner;
    return { id, tickets, sourcePath, addonId, normalMixed };
  });
  // The frozen rows must reconstruct the original pool, including ticket order.
  assert.deepEqual(
    candidates.flatMap(({ id, tickets }) => Array(tickets).fill(id)),
    Array.from(mixedTickets),
  );

  const duplicates = [];
  for (const [id, history] of histories) {
    if (history.length > 1) duplicates.push({ id, registrations: history });
  }

  return {
    schemaVersion: 1,
    reference: {
      repository: 'yutokure/yu-roguelike',
      commit: COMMIT,
      manifest: MANIFEST,
      registry: 'main.js',
      consumer: 'games/exothello.js',
    },
    profile: 'normalMixed',
    counts: {
      manifestEntries: manifestEntries.length,
      addonDefinitions: registrations.length,
      standardCandidates: standardIds.size,
      addonCandidates: histories.size,
      duplicateIds: duplicates.length,
      candidates: candidates.length,
      tickets: mixedTickets.length,
    },
    manifestEntries,
    candidates,
    duplicates,
  };
}

function main(args) {
  const [checkout, option, ...rest] = args;
  assert.ok(checkout && (!option || option === '--check') && rest.length === 0,
    'Usage: node tools/inventory-dungeon-generators.cjs <reference-checkout> [--check]');
  const generated = `${JSON.stringify(inventory(checkout), null, 2)}\n`;
  if (option === '--check') {
    const frozen = readFileSync(INVENTORY, 'utf8').replace(/\r\n/g, '\n');
    assert.ok(generated === frozen, 'Regenerated inventory differs from docs/dungeon-generators.json');
    process.stdout.write('Dungeon generator inventory matches the pinned reference.\n');
  } else {
    process.stdout.write(generated);
  }
}

main(process.argv.slice(2));
