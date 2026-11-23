// Headless RX01 adapter for the generated upstream excerpts.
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

// Host presentation and current-world progress have no role in the probe scenarios.
function populateBdimRandomTypeSelect() {}
function getMaxFloor() { return 10; }

// Synthetic input for the real geo-fixed-labyrinth algorithm. It is wider and
// shorter than the request, so one fixture checks both clipping and wall padding.
const probeFixedFloors = { maps: [{ floor: 1, layout: [
  '#############',
  '#...........#',
  '#..##.......#',
  '#..#####....#',
  '#...........#',
  '##########..#',
  '#############',
] }] };

function initializeProbePack() {
  registerAddonStructures(structures, 'geometric_pack');
  registerAddonGenerators([
    { id: 'structure-mosaic', algorithm: genStructureMosaic },
    { id: 'geo-fixed-labyrinth', algorithm: generateGeoFixed, floors: probeFixedFloors },
  ], 'geometric_pack');
  registerAddonGenerators([{ id: 'axis-gallery', algorithm: carveAxisGalleries }], 'axis_gallery_pack');
  if (DungeonGenRegistry.size !== 3 || StructureRegistry.size !== 4 || FixedMapRegistry.size !== 1) {
    throw new Error('Incomplete RX01 generator registration');
  }
}

function generateProbeStage({ type, tilesX, tilesY }) {
  if (type !== 'mixed') throw new Error(`Unexpected generation profile: ${type}`);
  const ticket = Math.floor(Math.random() * MIXED_TICKET_COUNT);
  const selected = SUPPORTED_TICKETS.find(({ start, end }) => start <= ticket && ticket < end);
  if (!selected) throw new Error(`Unsupported normalMixed ticket ${ticket} in the RX01 pack`);

  dungeonLevel = 1;
  mapState.setSize(tilesX, tilesY);
  map = mapState.setMap(Array.from({ length: tilesY }, () => Array(tilesX).fill(1)));
  tileMeta = mapState.resetTileMeta();
  switch (selected.id) {
    case 'field': generateFieldType(); break;
    case 'rooms': generateRoomsType(); break;
    case 'grid': generateGridType(); break;
    default:
      if (!DungeonGenRegistry.has(selected.id)) throw new Error(`Missing RX01 generator ${selected.id}`);
      runAddonGenerator(selected.id);
  }

  const { width, height } = mapState;
  for (let x = 0; x < width; x++) {
    map[0][x] = 1;
    map[height - 1][x] = 1;
  }
  for (let y = 0; y < height; y++) {
    map[y][0] = 1;
    map[y][width - 1] = 1;
  }
  ensureMinimumFloors(10);
  Math.random(); // The original stage ID consumes one draw before EX places stones.
  return { tiles: map, tileMeta, type: selected.id };
}

function runSeededCase(request, generateStage = generateProbeStage) {
  const { generator_id, width, height, seed } = request;
  const previousRandom = Math.random;
  let randomDraws = 0;
  let state = seed >>> 0;
  Math.random = () => {
    randomDraws++;
    state = (state + 0x6d2b79f5) >>> 0;
    let value = Math.imul(state ^ (state >>> 15), state | 1);
    value ^= value + Math.imul(value ^ (value >>> 7), value | 61);
    return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
  };

  try {
    let stage;
    let terrain;
    const dungeon = { generateStage(options) {
      stage = generateStage(options);
      if (stage.error) throw stage.error;
      if (stage.type !== generator_id) throw new Error(`Expected ${generator_id}, generated ${stage.type}`);
      return stage;
    } };
    const { board } = setupDungeon({ settings: { width, height, victory: 'most' }, opts: { dungeon } },
      (before) => { terrain = before.map((row) => row.map((cell) => cell === WALL ? '#' : '.').join('')); });
    const y = board.findIndex((row) => row.includes(WHITE));
    const x = board[y].indexOf(WHITE);
    const wallsOverwritten = [[0, 0], [1, 0], [0, 1], [1, 1]]
      .filter(([dx, dy]) => terrain[y + dy][x + dx] === '#').length;
    const symbols = { [EMPTY]: '.', [WALL]: '#', [BLACK]: 'B', [WHITE]: 'W' };
    const result = {
      ...request,
      source_size: [stage.tiles[0].length, stage.tiles.length],
      terrain,
      board: board.map((row) => row.map((cell) => symbols[cell]).join('')),
      opening: { x, y, walls_overwritten: wallsOverwritten },
      random_draws: randomDraws,
    };
    if (generator_id === 'axis-gallery') {
      result.meta_samples = [[2, 1], [1, 2], [2, 2]].map(([x, y]) => stage.tileMeta[y][x]);
    }
    return result;
  } finally {
    Math.random = previousRandom;
  }
}

function runGenerationProbe() {
  if (typeof document !== 'undefined') throw new Error('RX01 generation probe expects a DOM-free isolate');
  initializeProbePack();
  return {
    ok: true,
    generator_version: GENERATION_SOURCE,
    rng_version: 'mulberry32-v1',
    profile: 'normalMixed',
    first_player: 'black',
    cases: PROBE_CASES.map((request) => runSeededCase(request)),
  };
}
