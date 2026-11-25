// Research ABI. The production search specializes MidgameSearch on EvaluationV3.
namespace {
struct PatternWeight {
    std::int32_t key;
    std::int32_t weight;
};

struct PatternReply {
    std::int32_t passed;
    std::int32_t root_evaluation;
    std::int32_t legal_count;
    std::int32_t windows;
    std::uint64_t nodes;
    std::uint64_t window_updates;
    std::uint64_t pattern_bytes;
    std::uint64_t preparation_us;
    std::uint64_t search_us;
};

struct PatternWindow {
    std::array<std::uint16_t, 9> cells{};
    unsigned code{};
    int value{};
    Byte kind{};
    Byte length{};
    Byte playable{};
    Byte occupied{};
    bool dirty{};
};

// Expand learned keys into their raw orientations once. Only kinds present in
// the rule head allocate tables (3 Ki entries for a line; 768 Ki for a patch).
class LocalPatterns {
    struct Touch { std::uint16_t window; Byte shift; };
    std::array<std::vector<int>, 2> values;
    std::vector<PatternWindow> windows;
    std::vector<std::vector<Touch>> touching;
    std::vector<std::uint16_t> dirty;
    std::array<int, 2> counts{};
    std::array<std::int64_t, 2> sums{};

    static constexpr int codes(int kind) noexcept { return kind == 0 ? 262144 : 1024; }

    static int transform(int kind, int code, int orientation, bool swap) noexcept {
        int result = 0;
        for (int i = 0; i < (kind == 0 ? 9 : 5); ++i) {
            int source;
            if (kind == 0) {
                int x = i % 3, y = i / 3;
                if (orientation & 4) std::swap(x, y);
                if (orientation & 2) x = 2 - x;
                if (orientation & 1) y = 2 - y;
                source = 3 * y + x;
            } else {
                source = orientation ? 4 - i : i;
            }
            int digit = (code >> (2 * source)) & 3;
            if (swap && (digit == 1 || digit == 2)) digit = 3 - digit;
            result |= digit << (2 * i);
        }
        return result;
    }

    void expand(int key, int weight) {
        const int kind = key >> 20;
        const int phase = (key >> 18) & 3;
        const int code = key & ((1 << 18) - 1);
        const int orientations = kind == 0 ? 8 : 2;
        std::array<int, 8> raw{}, swapped{};
        for (int t = 0; t < orientations; ++t) {
            raw[t] = transform(kind, code, t, false);
            swapped[t] = transform(kind, code, t, true);
        }
        // Noncanonical asset keys have zero frequency, including motifs
        // equal to their own color inverse.
        if (*std::min_element(raw.begin(), raw.begin() + orientations) != code ||
            *std::min_element(swapped.begin(), swapped.begin() + orientations) <= code) return;
        auto& table = values[kind];
        if (table.empty()) table.resize(3 * codes(kind));
        for (int t = 0; t < orientations; ++t) {
            if (std::find(raw.begin(), raw.begin() + t, raw[t]) != raw.begin() + t) continue;
            for (int p = 0; p < 3; ++p) {
                if (phase == 3 || phase == p) {
                    table[p * codes(kind) + raw[t]] += weight;
                    table[p * codes(kind) + swapped[t]] -= weight;
                }
            }
        }
    }

    int lookup(const PatternWindow& w, unsigned code, int occupied) const noexcept {
        const int phase = std::min(2, 3 * occupied / w.playable);
        return values[w.kind][phase * codes(w.kind) + code];
    }

    void change_cell(int square, int before, int after) noexcept {
        for (const auto& [id, shift] : touching[square]) {
            auto& w = windows[id];
            if (!w.dirty) {
                w.dirty = true;
                dirty.push_back(id);
            }
            w.code ^= static_cast<unsigned>(before ^ after) << shift;
            w.occupied += (after != 0) - (before != 0);
        }
    }

public:
    std::uint64_t updates = 0;

    LocalPatterns(int width, int height, const Byte* walls, const Byte* stones,
                  const PatternWeight* weights, int weight_count, MidgameControl& control)
        : touching(width * height) {
        for (int i = 0; i < weight_count; ++i) {
            if (i % 64 == 0 && control.stop()) return;
            if (weights[i].key >= 0 && weights[i].weight) expand(weights[i].key, weights[i].weight);
        }
        // Each playable center admits one patch and at most four lines:
        // 20,480 windows even on the largest legal board.
        const int size = width * height;
        constexpr int dx[] = {1, 0, 1, 1}, dy[] = {0, 1, 1, -1};
        for (int center = 0; center < size; ++center) {
            if (center % 32 == 0 && control.stop()) return;
            if (walls[center]) continue;
            for (int shape = -1; shape < 4; ++shape) {
                PatternWindow w;
                w.kind = shape < 0 ? 0 : 1;
                if (values[w.kind].empty()) continue;
                w.length = w.kind == 0 ? 9 : 5;
                for (int i = 0; i < w.length; ++i) {
                    const int x = center % width + (shape < 0 ? i % 3 - 1 : (i - 2) * dx[shape]);
                    const int y = center / width + (shape < 0 ? i / 3 - 1 : (i - 2) * dy[shape]);
                    int cell = size, digit = 3;
                    if (x >= 0 && x < width && y >= 0 && y < height && !walls[y * width + x]) {
                        cell = y * width + x;
                        digit = stones[cell];
                        ++w.playable;
                        w.occupied += digit != 0;
                    }
                    w.cells[i] = static_cast<std::uint16_t>(cell);
                    w.code |= static_cast<unsigned>(digit) << (2 * i);
                }
                if (w.playable < 2) continue;
                w.value = lookup(w, w.code, w.occupied);
                sums[w.kind] += w.value;
                ++counts[w.kind];
                const auto index = static_cast<std::uint16_t>(windows.size());
                for (int i = 0; i < w.length; ++i) {
                    if (w.cells[i] < size) touching[w.cells[i]].push_back({index, static_cast<Byte>(2 * i)});
                }
                windows.push_back(w);
            }
        }
        dirty.reserve(windows.size());
    }

    template <std::size_t Words>
    void changed(int side, int square, Bits<Words> flips, bool undo) noexcept {
        if (windows.empty()) return;
        const int own = side + 1, other = (side ^ 1) + 1;
        change_cell(square, undo ? own : 0, undo ? 0 : own);
        for (int cell = flips.take_first(); cell != no_square; cell = flips.take_first()) {
            change_cell(cell, undo ? own : other, undo ? other : own);
        }
        for (auto index : dirty) {
            auto& w = windows[index];
            const int next = lookup(w, w.code, w.occupied);
            sums[w.kind] += next - w.value;
            w.value = next;
            w.dirty = false;
        }
        updates += dirty.size();
        dirty.clear();
    }

    std::size_t allocated_bytes() const noexcept {
        std::size_t bytes = sizeof(*this) + windows.capacity() * sizeof(PatternWindow)
            + dirty.capacity() * sizeof(std::uint16_t) + touching.capacity() * sizeof(std::vector<Touch>);
        for (const auto& table : values) bytes += table.capacity() * sizeof(int);
        for (const auto& links : touching) bytes += links.capacity() * sizeof(Touch);
        return bytes;
    }

    int size() const noexcept { return static_cast<int>(windows.size()); }
    const std::array<int, 2>& denominators() const noexcept { return counts; }
    const std::array<std::int64_t, 2>& totals() const noexcept { return sums; }

    template <std::size_t Words>
    std::array<std::int64_t, 2> recompute(const Board<Words>& board) noexcept {
        std::array<std::int64_t, 2> result{};
        for (const auto& w : windows) {
            unsigned code = 0;
            int occupied = 0;
            for (int i = 0; i < w.length; ++i) {
                const int cell = w.cells[i];
                const int digit = cell == board.squares ? 3 : board.discs[0].has(cell) ? 1 : 2 * board.discs[1].has(cell);
                occupied += digit == 1 || digit == 2;
                code |= static_cast<unsigned>(digit) << (2 * i);
            }
            result[w.kind] += lookup(w, code, occupied);
        }
        updates += windows.size();
        return result;
    }
};

template <std::size_t Words>
class PatternEvaluation : public EvaluationV3<Words> {
    using Base = EvaluationV3<Words>;
    using Set = Bits<Words>;
    using Base::board;
    using Base::least;
    using Base::neighbors;
    using Base::without;
    const bool rebuild;
    std::array<int, 10> weights{};
    bool has_global = false;
    struct Region { Set cells; int capacity; };
    std::vector<Region> regions;

    static int relative(int own, int other, int smoothing) noexcept {
        return 256 * (own - other) / (smoothing + own + other);
    }

    std::pair<int, int> capture_options(int side, Set moves) const noexcept {
        if (moves.count() > 4) return {this->min_flips(side, moves, nullptr), 0};
        if (!moves.any()) return {};
        int smallest = board.squares, largest = 0;
        for (int i = moves.take_first(); i != no_square; i = moves.take_first()) {
            const int n = board.flips(side, i).count();
            smallest = std::min(smallest, n);
            largest = std::max(largest, n);
        }
        return {smallest, largest - smallest};
    }

    std::int64_t global(int side, const Set& moves, const Set& replies) const noexcept {
        const auto& own = board.discs[side];
        const auto& other = board.discs[side ^ 1];
        Set both = moves; both |= replies;
        Set occupied = own; occupied |= other;
        const Set frontier = neighbors(occupied) & board.empty;
        Set active;
        int capacity = 0, live_count = 0, live_diff = 0, weighted = 0, phase_sum = 0;
        for (const auto& region : regions) {
            const int options = (both & region.cells).count();
            if (!options) continue;
            active |= region.cells;
            capacity += region.capacity;
            const int n = (occupied & region.cells).count();
            const int margin = (own & region.cells).count() - (other & region.cells).count();
            live_count += n;
            live_diff += margin;
            const int engaged = n + 2 * (frontier & region.cells).count();
            const int phase = (3 * (100 * n / region.capacity) + 100 * n / engaged) / 4;
            weighted += margin * (10 + 90 * phase * phase / 10000);
            phase_sum += phase * options;
        }
        const int tactical = std::min(100, 3 * (100 - phase_sum / std::max(1, both.count())));
        const int fixed = board.counts[side] - board.counts[side ^ 1] - live_diff;
        const int disc_capacity = std::max(1, capacity + occupied.count() - live_count);
        const int material_scale = 8 * static_cast<int>(std::sqrt(disc_capacity));
        std::array<int, 10> f{};
        f[0] = 256 * weighted / (100 * material_scale + std::abs(weighted));
        f[1] = 256 * fixed / (material_scale + std::abs(fixed));
        f[2] = relative(moves.count(), replies.count(), 4);
        const Set empty = active & board.empty;
        Set exposed = neighbors(frontier & empty);
        const int stable = relative(this->stable_count(own & active, nullptr),
                                    this->stable_count(other & active, nullptr), 4 + static_cast<int>(std::sqrt(capacity)));
        if (least) {
            const auto [take, choice] = capture_options(side, moves);
            const auto [other_take, other_choice] = capture_options(side ^ 1, replies);
            f[3] = relative((own & exposed).count(), (other & exposed).count(), 4);
            f[4] = stable;
            f[5] = relative(other_take, take, 2);
            f[6] = relative(choice, other_choice, 3);
            f[7] = 256 * (static_cast<int>(replies.any()) - static_cast<int>(moves.any()));
        } else {
            const Set potential = neighbors(other) & empty, opposite = neighbors(own) & empty;
            f[3] = relative(without(potential, moves).count(), without(opposite, replies).count(), 6);
            const Set anchors = this->anchors() & empty;
            Set adjacent, diagonal;
            for (int i = 0; i < 4; ++i) {
                adjacent |= board.advance(anchors, i);
                diagonal |= board.advance(anchors, i + 4);
            }
            exposed = without(without(exposed, diagonal), adjacent);
            adjacent = without(adjacent, diagonal);
            f[4] = relative((own & exposed).count(), (other & exposed).count(), 4);
            f[5] = stable;
            f[6] = relative((moves & anchors).count(), (replies & anchors).count(), 2);
            f[7] = relative((own & adjacent).count(), (other & adjacent).count(), 2);
            f[8] = relative((own & diagonal).count(), (other & diagonal).count(), 2);
            const Set holes = without(this->edges() & potential & opposite, anchors);
            f[9] = relative((moves & holes).count(), (replies & holes).count(), 4);
        }
        std::int64_t numerator = 0;
        for (std::size_t i = 0; i < f.size(); ++i) {
            const int scaled = i < 2 ? f[i] : f[i] * tactical / 100;
            numerator += static_cast<std::int64_t>(scaled) * weights[i];
        }
        return numerator;
    }

public:
    LocalPatterns patterns;

    PatternEvaluation(Board<Words>& board, int width, int height, const Byte* walls, const Byte* stones,
                      Set combined, bool least, const PatternWeight* head, int head_size,
                      bool rebuild, MidgameControl& control)
        : Base(board, width, height, walls, combined, least, control.token), rebuild(rebuild),
          patterns(width, height, walls, stones, head, head_size, control) {
        for (int i = 0; i < head_size; ++i) {
            if (head[i].key < 0) {
                weights[-1 - head[i].key] = head[i].weight;
                has_global |= head[i].weight != 0;
            }
        }
        if (!has_global) return;
        // All descendants' legal squares lie within root-active components.
        // The D0 global head computes normalization on the leaf-active subset.
        Set unseen = this->active();
        while (unseen.any() && !control.stop()) {
            Set seed = unseen;
            Set root;
            root.set(seed.take_first());
            Set region = Base::active_area(width, height, walls, root, control.token);
            regions.push_back({region, region.count()});
            unseen = without(unseen, region);
        }
    }

    void changed(int side, int square, const Set& flips, bool undo) noexcept {
        if (!rebuild) patterns.changed(side, square, flips, undo);
    }

    int score(int side, const Set& moves, const Set& replies, const std::atomic_bool*) noexcept {
        const auto sums = rebuild ? patterns.recompute(board) : patterns.totals();
        const auto counts = patterns.denominators();
        const std::int64_t patches = std::max(1, counts[0]), lines = std::max(1, counts[1]);
        const std::int64_t sign = side == 0 ? 1 : -1;
        // Weights have 16 fractional bits; a full normalized point is 4096.
        // Bounds (at most 4096 patches, 16384 lines, |weight| <= 2^22)
        // leave headroom in signed 64-bit arithmetic. Round exact ties to even.
        const std::int64_t total = sign * 256 * (lines * sums[0] + patches * sums[1])
            + (has_global ? global(side, moves, replies) * patches * lines : 0);
        const auto denominator = 16 * 256 * patches * lines;
        const auto magnitude = std::abs(total);
        auto rounded = magnitude / denominator;
        const auto doubled = 2 * (magnitude % denominator);
        if (doubled > denominator || (doubled == denominator && (rounded & 1))) ++rounded;
        const int limited = static_cast<int>(std::min<std::int64_t>(4096, rounded));
        return total < 0 ? -limited : limited;
    }
};
} // namespace

// Scores are meaningful only on successful return. depth=0 probes the
// evaluator (including terminal boards); depth>0 returns every legal root
// move, including an explicit root-pass indicator in the reply.
REX_EXPORT int rex_core_pattern_search_v1(int width, int height, const Byte* walls, const Byte* stones,
                                         int side, int least, const PatternWeight* head, int head_size,
                                         int depth, std::uint64_t budget_us, int rebuild,
                                         PatternReply* reply, std::int32_t* scores) noexcept {
    if (!reply || !scores || !head || head_size < 0 || head_size > (1 << 21) || least < 0 || least > 1 ||
        depth < 0 || depth > max_midgame_depth || !budget_us || budget_us > 60'000'000 || rebuild < 0 || rebuild > 1) {
        return invalid_input;
    }
    const auto started = Clock::now();
    MidgameControl control{started + std::chrono::microseconds(budget_us), 0, nullptr};
    int previous = -11;
    for (int i = 0; i < head_size; ++i) {
        const int key = head[i].key;
        if (key <= previous || key < (least ? -8 : -10) || key >= (2 << 20) ||
            (key >= (1 << 20) && (key & ((1 << 18) - 1)) >= 1024) ||
            head[i].weight < -(64 << 16) || head[i].weight > (64 << 16)) return invalid_input;
        previous = key;
    }
    *reply = {};
    return with_board(width, height, walls, stones, side, [&](auto& board) {
        try {
            auto moves = board.legal(side - 1);
            auto replies = board.legal((side - 1) ^ 1);
            auto combined = moves; combined |= replies;
            PatternEvaluation evaluation(board, width, height, walls, stones, combined,
                                         least != 0, head, head_size, rebuild != 0, control);
            if (control.stop()) return control.status;
            reply->windows = evaluation.patterns.size();
            reply->pattern_bytes = evaluation.patterns.allocated_bytes();
            const auto prepared = Clock::now();
            reply->preparation_us = std::chrono::duration_cast<std::chrono::microseconds>(prepared - started).count();
            reply->root_evaluation = evaluation.score(side - 1, moves, replies, nullptr);
            if (depth) {
                int turn = side - 1;
                if (!moves.any() && replies.any()) {
                    reply->passed = side;
                    turn ^= 1;
                    moves = replies;
                }
                MidgameSearch search(board, evaluation, control, least != 0, 0);
                reply->legal_count = moves.count();
                std::fill_n(scores, board.squares, -utility_infinity);
                for (int square = moves.take_first(); square != no_square; square = moves.take_first()) {
                    if (control.stop()) break;
                    SearchLine line;
                    scores[square] = search.pvs(square, turn, depth, -utility_infinity, utility_infinity, true, line);
                }
            }
            reply->search_us = std::chrono::duration_cast<std::chrono::microseconds>(Clock::now() - prepared).count();
            reply->nodes = control.nodes;
            reply->window_updates = evaluation.patterns.updates;
            control.stop();
            return control.status;
        } catch (const std::bad_alloc&) {
            return no_memory;
        }
    });
}
