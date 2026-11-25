// The midgame ABI publishes completed root iterations synchronously.
constexpr int max_midgame_depth = 128;
constexpr int win_bonus = 8192;
constexpr int utility_infinity = 16384;
constexpr int adaptive_move_order = 1;
constexpr int ranked_table = 2;
constexpr int parallel_root = 4;
constexpr int late_move_reductions = 8;
constexpr int aspiration_search = 16;
constexpr int split_best_root = 32;
constexpr int table_budget_mask = 7 << 6;
constexpr int four_way_table = 512;
constexpr int midgame_policy_mask = adaptive_move_order | ranked_table | parallel_root | late_move_reductions |
    aspiration_search | split_best_root | table_budget_mask | four_way_table;
constexpr std::uint32_t terminal_line = 1;
constexpr std::uint32_t solved_line = 2;
constexpr std::uint32_t full_pv = 4;

int terminal_utility(int difference, bool least) noexcept {
    const int utility = least ? -difference : difference;
    return utility + (utility > 0 ? win_bonus : utility < 0 ? -win_bonus : 0);
}

struct CandidateLine {
    std::int32_t square;
    std::int32_t utility;
    std::uint32_t flags;
    std::uint32_t pv_length;
    std::array<std::int32_t, max_midgame_depth> pv;
};

struct MidgameSnapshot {
    std::int32_t depth;
    std::int32_t passed;
    std::int32_t legal_count;
    std::int32_t solved;
    std::int32_t root_utility;
    std::uint64_t nodes;
    std::uint32_t candidate_count;
    const CandidateLine* candidates;
    std::uint64_t tt_hits;
    std::uint64_t tt_cutoffs;
    std::uint64_t mobility_probes;
    std::uint32_t threads;
    std::uint32_t selective;
    std::uint64_t reduction_trials;
    std::uint64_t reduction_cuts;
    std::uint32_t wdl = 0;
    std::uint64_t aspiration_high = 0;
    std::uint64_t aspiration_low = 0;
    std::uint64_t retry_nodes = 0;
};

using MidgameCheckpoint = void (*)(const MidgameSnapshot*, void*);

struct MidgameControl {
    Clock::time_point deadline;
    std::uint64_t limit;
    const std::atomic_bool* token;
    std::uint64_t nodes = 0;
    Status status = complete;

    bool stop(bool check_clock = true) noexcept {
        if (status != complete) return true;
        if (token && token->load(std::memory_order_relaxed)) {
            status = cancelled;
        } else if (check_clock && Clock::now() >= deadline) {
            status = timeout;
        }
        return status != complete;
    }

    bool visit(unsigned clock_interval) noexcept {
        if (stop(nodes % clock_interval == 0)) return false;
        if (limit && nodes == limit) {
            status = node_limit;
            return false;
        }
        ++nodes;
        return true;
    }
};

struct SearchLine {
    std::array<std::uint16_t, max_midgame_depth> pv;
    std::uint32_t length = 0;
    std::uint32_t flags = full_pv;

    void copy(const SearchLine& source) noexcept {
        length = source.length;
        flags = source.flags;
        std::copy_n(source.pv.begin(), length, pv.begin());
    }

    void prepend(int square, const SearchLine& rest) noexcept {
        pv[0] = static_cast<std::uint16_t>(square);
        length = rest.length + 1;
        flags = rest.flags;
        std::copy_n(rest.pv.begin(), rest.length, pv.begin() + 1);
    }
};

template <std::size_t Words, class Evaluator = EvaluationV3<Words>>
class MidgameSearch {
    using Set = Bits<Words>;
    enum Bound { exact, lower, upper };

    struct Entry {
        std::array<Set, 2> discs;
        std::int16_t utility = 0;
        std::int16_t square = no_square;
        std::uint8_t side = 0;
        std::uint8_t depth = 0;
        std::uint8_t flags = 0;
        std::uint8_t generation = 0;
        Bound bound = exact;
    };

    class MoveOrder {
        struct Choice { int priority; int square; };

    public:
        MoveOrder(const Set& moves, int first, const Set& anchors, const Set& edges, bool least) noexcept
            : first(first) {
            Set rest = moves;
            if (first != no_square) rest.clear(first);
            const Set anchor_moves = rest & anchors;
            rest ^= anchor_moves;
            if (least) {
                tiers = {rest, anchor_moves, Set{}};
            } else {
                const Set edge_moves = rest & edges;
                rest ^= edge_moves;
                tiers = {anchor_moves, edge_moves, rest};
            }
        }

        int next() noexcept {
            if (first != no_square) {
                const int square = first;
                first = no_square;
                return square;
            }
            if (preordered) {
                return next_choice < count ? choices[next_choice++].square : no_square;
            }
            while (tier < tiers.size()) {
                const int square = tiers[tier].take_first();
                if (square != no_square) return square;
                ++tier;
            }
            return no_square;
        }

        template <class Priority>
        void rank(Set moves, Priority priority) noexcept {
            if (first != no_square) moves.clear(first);
            for (int square = moves.take_first(); square != no_square; square = moves.take_first()) {
                choices[count++] = Choice{priority(square), square};
            }
            std::sort(choices.begin(), choices.begin() + count, [](const Choice& left, const Choice& right) {
                return left.priority != right.priority ? left.priority > right.priority : left.square < right.square;
            });
            preordered = true;
        }

    private:
        std::array<Choice, 16> choices;
        std::size_t count = 0;
        std::size_t next_choice = 0;
        bool preordered = false;
        std::array<Set, 3> tiers;
        std::size_t tier = 0;
        int first;
    };

    Board<Words>& board;
    Evaluator& evaluation;
    MidgameControl& control;
    const bool least;
    const bool adaptive_order;
    const bool allow_reductions;
    const std::size_t ways;
    std::unique_ptr<Entry[]> table;
    std::size_t table_mask = 0;
    std::uint8_t generation = 0;
    std::array<std::array<std::uint8_t, 4096>, 2> history{};
    bool inside_reduction = false;

    Entry* slot(int side, int depth) const noexcept {
        if (!table || depth < 2) return nullptr;
        constexpr std::uint64_t mix = 0x9e3779b97f4a7c15ULL;
        Word hash = mix * (side + 1);
        for (const auto& discs : board.discs) {
            for (Word word : discs.words) {
                const Word folded = (word ^ (word >> 29)) * mix;
                hash ^= folded;
                hash = std::rotl(hash, 23);
            }
        }
        hash ^= hash >> 31;
        return &table[(hash & table_mask) * ways];
    }

    Entry* match(Entry* bucket, int side) const noexcept {
        if (bucket) {
            for (std::size_t offset = 0; offset < ways; ++offset) {
                Entry& candidate = bucket[offset];
                if (candidate.depth && candidate.side == side && candidate.discs == board.discs) return &candidate;
            }
        }
        return nullptr;
    }

    void remember(Entry* bucket, int side, int depth, int utility, int square, unsigned flags,
                  Bound bound) noexcept {
        if (!bucket) return;
        Entry* entry = bucket;
        if (ways > 1) {
            if (auto* existing = match(bucket, side)) {
                if (existing->depth > depth || (existing->depth == depth && existing->bound == exact && bound != exact)) {
                    return;
                }
                entry = existing;
            } else {
                const auto value = [this](const Entry& stored) {
                    return stored.depth == 0 ? -2048
                        : 2 * stored.depth + (stored.bound == exact ? 8 : 0) - 4 * (generation - stored.generation);
                };
                for (std::size_t index = 1; index < ways; ++index) {
                    if (value(bucket[index]) < value(*entry)) entry = bucket + index;
                }
            }
        }
        entry->discs = board.discs;
        entry->utility = static_cast<std::int16_t>(utility);
        entry->square = static_cast<std::int16_t>(square);
        entry->side = static_cast<std::uint8_t>(side);
        entry->depth = static_cast<std::uint8_t>(depth);
        entry->flags = static_cast<std::uint8_t>(flags & ~full_pv);
        entry->generation = generation;
        entry->bound = bound;
    }

    int move_priority(int side, int square, bool mobility) noexcept {
        const bool anchor = evaluation.anchors().has(square);
        int priority = history[side][square];
        priority += least ? -24 * anchor : 32 * anchor + 6 * evaluation.edges().has(square);
        if (mobility && !control.stop()) {
            const auto flips = board.flips(side, square);
            const int taken = board.play(side, square, flips);
            const auto replies = board.legal(side ^ 1);
            board.undo(side, square, flips, taken);
            ++mobility_probes;
            priority += least ? std::min(12, replies.count()) - 4 * taken
                : -5 * replies.count() - 12 * (replies & evaluation.anchors()).count();
        }
        return priority;
    }

    int descend(int square, int side, int depth, int alpha, int beta, SearchLine& line) noexcept {
        const auto flips = board.flips(side, square);
        const int count = board.play(side, square, flips);
        if constexpr (requires { evaluation.changed(side, square, flips, false); }) {
            evaluation.changed(side, square, flips, false);
        }
        SearchLine child;
        const int value = -visit(side ^ 1, depth - 1, -beta, -alpha, child);
        board.undo(side, square, flips, count);
        if constexpr (requires { evaluation.changed(side, square, flips, true); }) {
            evaluation.changed(side, square, flips, true);
        }
        if (control.status == complete) line.prepend(square, child);
        return value;
    }

    bool reduced_fail_low(int square, int side, int depth, int alpha, SearchLine& line, int& value) noexcept {
        const auto flips = board.flips(side, square);
        const int count = board.play(side, square, flips);
        const auto replies = board.legal(side ^ 1);
        SearchLine trial;
        if (replies.any()) {
            if constexpr (requires { evaluation.changed(side, square, flips, false); }) {
                evaluation.changed(side, square, flips, false);
            }
            ++reduction_trials;
            inside_reduction = true;
            value = -visit(side ^ 1, depth - 2, -alpha - 1, -alpha, trial, &replies);
            inside_reduction = false;
            if constexpr (requires { evaluation.changed(side, square, flips, true); }) {
                evaluation.changed(side, square, flips, true);
            }
        }
        board.undo(side, square, flips, count);
        if (!replies.any() || control.status != complete || value > alpha || (trial.flags & terminal_line)) {
            return false;
        }
        ++reduction_cuts;
        line.prepend(square, trial);
        line.flags &= ~(solved_line | full_pv);
        return true;
    }

public:
    MidgameSearch(Board<Words>& board, Evaluator& evaluation,
                  MidgameControl& control, bool least, int policies) noexcept
        : board(board), evaluation(evaluation), control(control), least(least),
          adaptive_order((policies & adaptive_move_order) != 0),
          allow_reductions((policies & late_move_reductions) != 0), ways((policies & four_way_table) ? 4 : (policies & ranked_table) ? 2 : 1) {
        // Bound memory by full keys, including the largest wall topologies.
        constexpr std::size_t cap = (2 * 1024 * 1024) / sizeof(Entry);
        std::size_t count = std::bit_floor(std::min<std::size_t>(8192, cap));
        constexpr std::array<unsigned, 8> mebibytes{0, 2, 8, 16, 32, 64, 128, 0};
        const auto budget = mebibytes[(policies & table_budget_mask) >> 6];
        if (budget) count = std::bit_floor((std::size_t{budget} << 20) / sizeof(Entry));
        table.reset(new (std::nothrow) Entry[count]);
        table_mask = count / ways - 1;
    }

    std::uint64_t tt_hits = 0;
    std::uint64_t tt_cutoffs = 0;
    std::uint64_t mobility_probes = 0;
    std::uint64_t reduction_trials = 0;
    std::uint64_t reduction_cuts = 0;

    void new_depth() noexcept { ++generation; }

    int terminal(int side) const noexcept {
        return terminal_utility(board.counts[side] - board.counts[side ^ 1], least);
    }

    MoveOrder ordered(const Set& moves, int first = no_square) const noexcept {
        if (first != no_square && !moves.has(first)) first = no_square;
        return MoveOrder(moves, first, evaluation.anchors(), evaluation.edges(), least);
    }

    int wide_priority(int side, int square, int width, int height) const noexcept {
        // A bounded local scan keeps initial ordering cheap with thousands of legal moves.
        constexpr int dx[] = {1, -1, 0, 0, 1, 1, -1, -1};
        constexpr int dy[] = {0, 0, 1, -1, 1, -1, 1, -1};
        const int x = square % width;
        const int y = square / width;
        int open = 0, opposing = 0, dangerous = 0;
        for (int direction = 0; direction < 8; ++direction) {
            const int nx = x + dx[direction];
            const int ny = y + dy[direction];
            if (nx < 0 || nx >= width || ny < 0 || ny >= height) continue;
            const int neighbor = ny * width + nx;
            open += board.empty.has(neighbor);
            opposing += board.discs[side ^ 1].has(neighbor);
            dangerous |= board.empty.has(neighbor) && evaluation.anchors().has(neighbor);
        }
        const int anchor = evaluation.anchors().has(square);
        return least ? open - 2 * opposing - 12 * anchor
                     : 16 * anchor + 5 * evaluation.edges().has(square) - 6 * dangerous - open;
    }

    int pvs(int square, int side, int depth, int alpha, int beta, bool first, SearchLine& line) noexcept {
        if (first || beta - alpha == 1) return descend(square, side, depth, alpha, beta, line);
        const int trial = descend(square, side, depth, alpha, alpha + 1, line);
        if (control.status == complete && alpha < trial && trial < beta) {
            return descend(square, side, depth, alpha, beta, line);
        }
        return trial;
    }

    int visit(int side, int depth, int alpha, int beta, SearchLine& line, const Set* passed_moves = nullptr) noexcept {
        if (!control.visit(Words <= 2 ? 32 : 8)) return 0;
        const int other = side ^ 1;
        Entry* bucket = slot(side, depth);
        int first = no_square;
        if (const auto* entry = match(bucket, side)) {
            ++tt_hits;
            first = entry->square;
            if (entry->depth == depth && beta - alpha == 1 &&
                (entry->bound == exact || (entry->bound == lower && entry->utility >= beta) ||
                 (entry->bound == upper && entry->utility <= alpha))) {
                ++tt_cutoffs;
                line.pv[0] = static_cast<std::uint16_t>(first);
                line.length = 1;
                line.flags = entry->flags;
                return entry->utility;
            }
        }

        const Set moves = passed_moves ? *passed_moves : board.legal(side);
        if (!moves.any()) {
            const Set replies = board.legal(other);
            if (replies.any()) return -visit(other, depth, -beta, -alpha, line, &replies);
            line.flags = terminal_line | solved_line | full_pv;
            return terminal(side);
        }
        if (!depth) {
            const int score = evaluation.score(side, moves, board.legal(other), control.token);
            if (control.stop(false)) return 0;
            line.flags = full_pv;
            return score;
        }

        int best = -utility_infinity;
        const int original_alpha = alpha;
        const std::uint64_t original_cuts = reduction_cuts;
        bool solved = true;
        auto order = ordered(moves, first);
        const int branches = adaptive_order || allow_reductions ? moves.count() : 0;
        if (adaptive_order && depth >= 2) {
            if (branches >= 2 && branches <= 12) {
                const bool mobility = Words <= 2 && depth >= (least ? 5 : 4);
                order.rank(moves, [&](int square) { return move_priority(side, square, mobility); });
                if (control.status != complete) return 0;
            }
        }
        const bool reduce = allow_reductions && !inside_reduction && !passed_moves && depth >= 5 && branches >= 6 &&
            beta - alpha == 1 && -2048 < alpha && alpha < 2048 && board.empty.count() >= std::max(18, depth + 6);
        Set protected_moves;
        if (reduce) {
            protected_moves = evaluation.anchors();
            const Set open_anchors = protected_moves & board.empty;
            for (std::size_t direction = 0; direction < 8; ++direction) {
                protected_moves |= board.advance(open_anchors, direction);
            }
        }
        int searched = 0;
        for (int square = order.next(); square != no_square; square = order.next()) {
            SearchLine candidate;
            int value = 0;
            const bool reduced = reduce && searched >= 3 && !protected_moves.has(square) &&
                reduced_fail_low(square, side, depth, alpha, candidate, value);
            if (!reduced && control.status == complete) {
                value = pvs(square, side, depth, alpha, beta, searched == 0, candidate);
            }
            if (control.status != complete) return 0;
            ++searched;
            solved &= (candidate.flags & solved_line) != 0;
            if (value > best) {
                best = value;
                line.copy(candidate);
            }
            alpha = std::max(alpha, best);
            if (alpha >= beta) {
                if (adaptive_order && depth >= 2) {
                    auto& score = history[side][square];
                    const int increment = std::min(16, depth * depth);
                    score = static_cast<std::uint8_t>(score + increment - score * increment / 32);
                }
                break;
            }
        }
        if (!solved) line.flags &= ~solved_line;
        if (reduction_cuts == original_cuts) {
            remember(bucket, side, depth, best, line.pv[0], line.flags,
                     best <= original_alpha ? upper : best >= beta ? lower : exact);
        } else {
            line.flags &= ~(solved_line | full_pv);
        }
        return best;
    }
};

template <std::size_t Words>
struct RootWorker {
    Board<Words> board;
    EvaluationV3<Words> evaluation;
    MidgameControl control;
    MidgameSearch<Words> search;

    RootWorker(const Board<Words>& source, int width, int height, const Byte* walls, const Bits<Words>& combined,
               const MidgameControl& main, bool least, int policies) noexcept
        : board(source), evaluation(board, width, height, walls, combined, least, main.token),
          control{main.deadline, 0, main.token}, search(board, evaluation, control, least, policies) {}
};

enum class EndgameMode { iterations, adaptive, margin, wdl };

// Each candidate requested for analysis has its own proof window. A game
// request can stop as soon as a win is proved on the three-valued scale.
template <std::size_t Words, typename Ranked>
Status run_endgame(Board<Words>& board, Bits<Words> active, int side, bool least, bool wdl,
                   int passed, int empties, int count, bool all, Ranked* ranked, CandidateLine* lines,
                   MidgameControl& control, Clock::time_point probe_deadline,
                   std::uint64_t& tt_hits, std::uint64_t& tt_cutoffs, MidgameCheckpoint callback, void* user) noexcept {
    if (control.stop()) return control.status;
    ExactSearch search(board, probe_deadline, control.limit, least, wdl, active, control.token);
    search.nodes = control.nodes;
    int best = -infinity;
    const int low = wdl ? -1 : -infinity;
    const int high = wdl ? 1 : infinity;
    for (int index = 0; index < count; ++index) {
        const int square = ranked[index].square;
        const auto flips = board.flips(side, square);
        const int flipped = board.play(side, square, flips);
        Variation pv;
        const int alpha = all ? low : std::max(low, best);
        const int utility = -search.visit(side ^ 1, -high, -alpha, false, empties - 1, pv);
        board.undo(side, square, flips, flipped);
        control.nodes = search.nodes;
        tt_hits += search.tt_hits;
        tt_cutoffs += search.tt_hits;
        search.tt_hits = 0;
        if (search.status != complete) return search.status;
        if (all || utility > best) {
            CandidateLine& line = lines[all ? index : 0];
            line.square = square;
            line.utility = wdl ? utility : terminal_utility(utility, false);
            line.flags = terminal_line | solved_line | full_pv;
            line.pv_length = 1;
            line.pv[0] = square;
            for (unsigned i = 0; i < pv.length; ++i) {
                if (pv.squares[i] != no_square) line.pv[line.pv_length++] = pv.squares[i];
            }
        }
        best = std::max(best, utility);
        if (!all && wdl && best == 1) break;
    }
    if (all) {
        std::sort(lines, lines + count, [](const CandidateLine& a, const CandidateLine& b) {
            return a.utility != b.utility ? a.utility > b.utility : a.square < b.square;
        });
    }
    if (control.stop()) return control.status;
    const MidgameSnapshot proof{empties, passed, count, 1, lines[0].utility, control.nodes,
        static_cast<std::uint32_t>(all ? count : 1), lines, tt_hits, tt_cutoffs, 0, 1, 0, 0, 0, wdl ? 1U : 0U};
    callback(&proof, user);
    return complete;
}

template <std::size_t Words>
Status run_midgame(Board<Words>& board, int width, int height, const Byte* walls, int side, bool least,
                   MidgameControl& control, int max_depth, bool fixed, bool all_candidates, int policies,
                   int preferred_square, MidgameCheckpoint callback, void* user,
                   EndgameMode mode = EndgameMode::iterations) noexcept {
    const int original = side;
    auto moves = board.legal(side);
    const auto replies = board.legal(side ^ 1);
    if (control.stop()) return control.status;

    int passed = 0;
    if (!moves.any()) {
        if (!replies.any()) {
            const int diff = board.counts[original] - board.counts[original ^ 1];
            const MidgameSnapshot snapshot{0, 0, 0, 1, terminal_utility(diff, least), 0, 0, nullptr, 0, 0, 0, 1, 0, 0, 0};
            callback(&snapshot, user);
            return complete;
        }
        passed = original + 1;
        side ^= 1;
    }

    auto combined = moves;
    combined |= replies;
    if (passed) moves = replies;
    EvaluationV3<Words> evaluation(board, width, height, walls, combined, least, control.token);
    if (control.stop()) return control.status;
    const int empties = (board.empty & evaluation.active()).count();
    const int cap = std::min(max_depth, empties);
    const int legal_count = moves.count();
    if (cap == 0 || legal_count == 0) return invalid_input;

    if ((policies & late_move_reductions) &&
        (width != 8 || height != 8 || fixed || all_candidates || passed || least || control.limit ||
         std::any_of(walls, walls + board.squares, [](Byte wall) { return wall != 0; }))) {
        policies &= ~late_move_reductions;
    }
    MidgameSearch<Words> search(board, evaluation, control, least, policies);
    std::array<std::unique_ptr<RootWorker<Words>>, 3> helpers;
    int participants = 1;
    if constexpr (Words <= 2) {
        const bool split = policies & split_best_root;
        if ((split || (all_candidates && (policies & parallel_root))) && !control.limit &&
            cap >= 3 && legal_count >= 4 && !(policies & late_move_reductions)) {
            const int requested = split && (policies & parallel_root) ? 4 : 2;
            for (; participants < requested; ++participants) {
                if (control.stop()) return control.status;
                auto& helper = helpers[participants - 1];
                helper.reset(new (std::nothrow) RootWorker(board, width, height, walls, combined, control, least, policies));
                if (!helper) break;
            }
        }
    }
    // A best-move partition writes its own incumbent, avoiding shared PV updates.
    const int output_count = all_candidates ? legal_count : participants;
    auto candidates = std::unique_ptr<CandidateLine[]>(new (std::nothrow) CandidateLine[output_count]);
    struct Ranked { int square; int utility; int order; };
    auto ranked = std::unique_ptr<Ranked[]>(new (std::nothrow) Ranked[legal_count]);
    if (!candidates || !ranked) return no_memory;
    auto order = search.ordered(moves, preferred_square);
    const bool wide = (policies & adaptive_move_order) && legal_count >= 80;
    for (int i = 0; i < legal_count; ++i) {
        const int square = order.next();
        const int priority = wide ? search.wide_priority(side, square, width, height) : 0;
        ranked[i] = Ranked{square, square == preferred_square ? utility_infinity : priority, i};
    }
    const auto compare_rank = [](const Ranked& left, const Ranked& right) {
        return left.utility != right.utility ? left.utility > right.utility : left.order < right.order;
    };
    if (wide) std::sort(ranked.get(), ranked.get() + legal_count, compare_rank);

    struct RootValue {
        int best = -utility_infinity;
        bool solved = true;
    };
    const auto search_partition = [&](MidgameSearch<Words>& engine, MidgameControl& limit, int depth,
                                      int first, int stride, int end, int slot, int low, int high) noexcept {
        int best = -utility_infinity;
        bool solved = true;
        for (int i = first; i < end; i += stride) {
            if (limit.stop()) break;
            SearchLine candidate;
            const int square = ranked[i].square;
            const int alpha = all_candidates ? -utility_infinity : std::max(best, low);
            const int value = engine.pvs(square, side, depth, alpha, high, i == first || all_candidates, candidate);
            if (limit.status != complete) break;
            solved &= (candidate.flags & solved_line) != 0;
            if (all_candidates || value > best) {
                CandidateLine& out = candidates[all_candidates ? i : slot];
                out.square = square;
                out.utility = value;
                out.flags = candidate.flags;
                out.pv_length = candidate.length;
                std::copy_n(candidate.pv.begin(), candidate.length, out.pv.begin());
                std::fill(out.pv.begin() + candidate.length, out.pv.end(), no_square);
            }
            best = std::max(best, value);
            ranked[i] = Ranked{square, value, i};
            if (best >= high) break;
        }
        return RootValue{best, solved};
    };

    int previous_score = 0, last_change = 0;
    std::uint64_t fail_high = 0, fail_low = 0, retry_nodes = 0;
    const bool proof_eligible = mode != EndgameMode::iterations && empties == cap && empties <= max_exact_empties;
    const auto prove = [&](bool wdl, Clock::time_point deadline) {
        return run_endgame(board, evaluation.active(), side, least, wdl, passed, empties, legal_count,
                           all_candidates, ranked.get(), candidates.get(), control, deadline,
                           search.tt_hits, search.tt_cutoffs, callback, user);
    };
    if (proof_eligible && mode == EndgameMode::wdl && (fixed || empties <= 7)) {
        return prove(true, control.deadline);
    }
    bool attempted = false;
    std::uint64_t previous_nodes = 0;
    for (int depth = fixed ? cap : 1; depth <= cap; ++depth) {
        const auto before = proof_eligible ? Clock::now() : Clock::time_point{};
        const auto before_nodes = control.nodes;
        const std::uint64_t previous_cuts = search.reduction_cuts;
        search.new_depth();
        bool solved = true;
        int best = -utility_infinity;
        int threads_used = 1;
        if (participants > 1 && depth >= 3) {
            // Search the previous PV move first. Its value supplies a lower
            // bound to each partition. Each worker has a private board and TT.
            auto first = search_partition(search, control, depth, 0, 1, 1, 0, -utility_infinity, utility_infinity);
            if (control.stop()) return control.status;
            CandidateLine incumbent = candidates[0];
            best = first.best;
            solved = first.solved;
            std::array<RootValue, 4> parts;
            std::array<std::thread, 3> threads;
            const auto run = [&](int slot) {
                auto& worker = *helpers[slot - 1];
                worker.search.new_depth();
                parts[slot] = search_partition(worker.search, worker.control, depth, slot + 1, participants,
                                              legal_count, slot, first.best, utility_infinity);
            };
            for (int slot = 1; slot < participants; ++slot) {
                try {
                    threads[slot - 1] = std::thread(run, slot);
                    ++threads_used;
                } catch (const std::system_error&) {
                    run(slot);
                }
            }
            parts[0] = search_partition(search, control, depth, 1, participants, legal_count, 0,
                                        first.best, utility_infinity);
            for (auto& thread : threads) if (thread.joinable()) thread.join();
            for (int slot = 0; slot < participants; ++slot) {
                if (slot && helpers[slot - 1]->control.status != complete) return helpers[slot - 1]->control.status;
                solved &= parts[slot].solved;
                if (parts[slot].best > best) {
                    best = parts[slot].best;
                    if (!all_candidates) incumbent = candidates[slot];
                }
            }
            if (!all_candidates) candidates[0] = incumbent;
        } else {
            int low = -utility_infinity, high = utility_infinity;
            if ((policies & aspiration_search) && depth >= 3 && !all_candidates && !fixed && !control.limit) {
                const int window = std::clamp(2 * last_change, 48, 512);
                low = std::max(low, previous_score - window);
                high = std::min(high, previous_score + window);
            }
            auto root = search_partition(search, control, depth, 0, 1, legal_count, 0, low, high);
            if (control.stop()) return control.status;
            if (root.best <= low || root.best >= high) {
                fail_low += root.best <= low;
                fail_high += root.best >= high;
                const auto start = control.nodes;
                root = search_partition(search, control, depth, 0, 1, legal_count, 0,
                                        -utility_infinity, utility_infinity);
                retry_nodes += control.nodes - start;
            }
            solved = root.solved;
            best = root.best;
        }
        if (control.stop()) return control.status;
        last_change = std::abs(best - previous_score);
        previous_score = best;
        const bool selective = search.reduction_cuts != previous_cuts;
        solved &= !selective;
        if (all_candidates) {
            std::sort(candidates.get(), candidates.get() + legal_count, [](const CandidateLine& left, const CandidateLine& right) {
                return left.utility != right.utility ? left.utility > right.utility : left.square < right.square;
            });
        }
        if (control.stop()) return control.status;
        MidgameSnapshot snapshot{depth, passed, legal_count, solved ? 1 : 0, best, control.nodes,
                                 static_cast<std::uint32_t>(all_candidates ? legal_count : 1), candidates.get(),
                                 search.tt_hits, search.tt_cutoffs, search.mobility_probes,
                                 static_cast<unsigned>(threads_used), selective ? 1U : 0U,
                                 search.reduction_trials, search.reduction_cuts, 0, fail_high, fail_low, retry_nodes};
        for (int slot = 1; slot < participants; ++slot) {
            const auto& worker = *helpers[slot - 1];
            snapshot.nodes += worker.control.nodes;
            snapshot.tt_hits += worker.search.tt_hits;
            snapshot.tt_cutoffs += worker.search.tt_cutoffs;
            snapshot.mobility_probes += worker.search.mobility_probes;
        }
        callback(&snapshot, user);
        if (solved || fixed) return complete;
        if (control.stop()) return control.status;
        std::sort(ranked.get(), ranked.get() + legal_count, compare_rank);
        if (proof_eligible && !fixed && !attempted) {
            if (mode == EndgameMode::wdl) return prove(true, control.deadline);
            const auto now = Clock::now();
            const auto remaining = control.deadline - now;
            const auto nodes = control.nodes - before_nodes;
            const bool direct = empties <= 7 && legal_count <= 5;
            const double growth = previous_nodes ? std::clamp(double(nodes) / previous_nodes, 1.5, 8.0) : 8.0;
            auto forecast = std::chrono::duration<double>(now - before);
            for (int i = depth; i < empties; ++i) forecast *= growth;
            previous_nodes = nodes;
            if (direct || (depth >= 2 && empties <= 16 && forecast < remaining)) {
                attempted = true;
                // A speculative probe shares the original node limit and
                // reserves time for deeper estimates if its forecast fails.
                const bool wdl_first = !direct && mode == EndgameMode::adaptive && !all_candidates
                                       && forecast > remaining / 3;
                const auto until = direct ? control.deadline : now + remaining / 4;
                const auto status = prove(wdl_first, until);
                if (status == complete) return wdl_first ? prove(false, control.deadline) : complete;
                if (status != timeout || direct || control.stop()) return status;
            }
        }
    }
    return complete;
}
