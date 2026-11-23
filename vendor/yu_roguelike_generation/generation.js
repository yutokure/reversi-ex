// Host for the pinned normal-mode generators, with the game's UI left unloaded.
const mapState = new MapState();
let map = mapState.map;
let tileMeta = mapState.tileMeta;
let dungeonLevel = 1;
let lastGeneratedGenType = null;
const currentMode = 'normal';
const DungeonGenRegistry = new Map();
const FixedMapRegistry = new Map();
const StructureRegistry = new Map();
const generatorHazardFlags = new Map();
const currentGeneratorHazards = { generatorId: null };
const TILE_SIZE = 20;
const GENERATION_RNG = 'mulberry32-v1';
let stageIssues = null;
let forcedGenerator = null;
let selectedGenerator = null;
let usedMixedFieldFallback = false;

// The reference normal-world default. The add-ons receive floor 1 from generateStage.
function getMaxFloor() { return 10; }
function populateBdimRandomTypeSelect() {} // Presentation-only registry notification.

const console = {
  warn(message, ...details) {
    if (stageIssues) {
      stageIssues.push([message, ...details.map(String)].join(' '));
    } else if (message !== 'structure id duplicated, overwriting:') {
      throw new Error([message, ...details.map(String)].join(' '));
    }
  },
  error(message, ...details) { this.warn(message, ...details); },
};

const window = globalThis;
window.registerDungeonAddon = (def) => {
  if (!def?.id) throw new Error('Missing dungeon add-on ID');
  registerAddonGenerators(def.generators, def.id);
  registerAddonStructures(def.structures, def.id);
};

function generationAddonEntries() {
  return window.DUNGEONTYPE_MANIFEST.map(({ entry }) => entry);
}

function seededRandom(seed) {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let value = Math.imul(state ^ (state >>> 15), state | 1);
    value ^= value + Math.imul(value ^ (value >>> 7), value | 61);
    return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
  };
}

function generateDungeonAttempt({ width, height, seed, generator_id = null, include_meta = false }) {
  const previousRandom = Math.random;
  const random = seededRandom(seed);
  let randomDraws = 0;
  Math.random = () => { randomDraws++; return random(); };
  forcedGenerator = generator_id;
  selectedGenerator = null;
  stageIssues = [];

  try {
    let stage;
    let terrain;
    const dungeon = { generateStage(options) { stage = generateStage(options); return stage; } };
    const { board } = setupDungeon({ settings: { width, height, victory: 'most' }, opts: { dungeon } },
      (before) => { terrain = before.map(row => row.map(cell => cell === WALL ? '#' : '.').join('')); });
    const y = board.findIndex(row => row.includes(WHITE));
    const x = board[y].indexOf(WHITE);
    const wallOverrides = [[0, 0], [1, 0], [0, 1], [1, 1]]
      .map(([dx, dy]) => [x + dx, y + dy]).filter(([px, py]) => terrain[py][px] === '#');
    const symbols = { [EMPTY]: '.', [WALL]: '#', [BLACK]: 'B', [WHITE]: 'W' };
    const result = {
      width, height, seed,
      generator_id: selectedGenerator,
      actual_generator_id: usedMixedFieldFallback ? 'field' : stage.type,
      source_size: [stage.tiles[0].length, stage.tiles.length],
      terrain,
      board: board.map(row => row.map(cell => symbols[cell]).join('')),
      opening: { x, y, walls_overwritten: wallOverrides.length },
      wall_overrides: wallOverrides,
      random_draws: randomDraws,
      diagnostics: stageIssues,
    };
    if (include_meta) result.tile_meta = stage.tileMeta;
    return result;
  } finally {
    Math.random = previousRandom;
    forcedGenerator = null;
    selectedGenerator = null;
    stageIssues = null;
    usedMixedFieldFallback = false;
  }
}

// Audit one observed mixed draw per candidate without forcing or skipping its draw.
function candidateRequests(width, height) {
  const pool = normalMixedTickets();
  const seeds = new Map([...new Set(pool)].map(id => [id, null]));
  let missing = seeds.size;
  for (let seed = 0; missing && seed < 100_000; seed++) {
    const id = pool[Math.floor(seededRandom(seed)() * pool.length)];
    if (seeds.get(id) === null) {
      seeds.set(id, seed);
      missing--;
    }
  }
  if (missing) throw new Error(`No audit seed for ${missing} mixed candidates`);
  return Array.from(seeds.values(), seed => ({ width, height, seed }));
}
