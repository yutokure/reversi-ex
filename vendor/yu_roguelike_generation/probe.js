// RX01 keeps the six original probes, including their synthetic fixed map.
const probeFixedFloors = { maps: [{ floor: 1, layout: [
  '#############',
  '#...........#',
  '#..##.......#',
  '#..#####....#',
  '#...........#',
  '##########..#',
  '#############',
] }] };

function runSeededCase(request) {
  const ticket = Math.floor(seededRandom(request.seed)() * MIXED_TICKET_COUNT);
  const selected = SUPPORTED_TICKETS.find(({ start, end }) => start <= ticket && ticket < end);
  if (!selected) throw new Error(`Unsupported normalMixed ticket ${ticket} in the RX01 probe`);

  const id = request.generator_id;
  const fixed = id === 'geo-fixed-labyrinth';
  const originalFloors = FixedMapRegistry.get(id);
  if (fixed) FixedMapRegistry.set(id, normalizeGeneratorFloors(probeFixedFloors, id, 'geometric_pack'));
  try {
    const { generator_id, source_size, terrain, board, opening, random_draws, diagnostics, tile_meta } =
      generateDungeonAttempt({ ...request, generator_id: null, include_meta: id === 'axis-gallery' });
    if (diagnostics.length) throw new Error(diagnostics.join('\n'));
    if (generator_id !== id) throw new Error(`Expected ${id}, generated ${generator_id}`);
    const result = { ...request, source_size, terrain, board, opening, random_draws };
    if (tile_meta) result.meta_samples = [[2, 1], [1, 2], [2, 2]].map(([x, y]) => tile_meta[y][x]);
    return result;
  } finally {
    if (fixed) FixedMapRegistry.set(id, originalFloors);
  }
}

function runGenerationProbe() {
  if (typeof document !== 'undefined') throw new Error('RX01 generation probe expects a DOM-free isolate');
  return {
    ok: true,
    generator_version: GENERATION_SOURCE,
    rng_version: GENERATION_RNG,
    profile: 'normalMixed',
    first_player: 'black',
    cases: PROBE_CASES.map(runSeededCase),
  };
}
