// The midgame ABI publishes completed root iterations synchronously.
constexpr int max_midgame_depth = 128;
constexpr int win_bonus = 8192;
constexpr int utility_infinity = 16384;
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

template <std::size_t Words>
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
        Bound bound = exact;
    };

    class MoveOrder {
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
            while (tier < tiers.size()) {
                const int square = tiers[tier].take_first();
                if (square != no_square) return square;
                ++tier;
            }
            return no_square;
        }

    private:
        std::array<Set, 3> tiers;
        std::size_t tier = 0;
        int first;
    };

    Board<Words>& board;
    EvaluationV3<Words>& evaluation;
    MidgameControl& control;
    const bool least;
    std::unique_ptr<Entry[]> table;
    std::size_t table_mask = 0;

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
        return &table[hash & table_mask];
    }

    int descend(int square, int side, int depth, int alpha, int beta, SearchLine& line) noexcept {
        const auto flips = board.flips(side, square);
        const int count = board.play(side, square, flips);
        SearchLine child;
        const int value = -visit(side ^ 1, depth - 1, -beta, -alpha, child);
        board.undo(side, square, flips, count);
        if (control.status == complete) line.prepend(square, child);
        return value;
    }

public:
    MidgameSearch(Board<Words>& board, EvaluationV3<Words>& evaluation,
                  MidgameControl& control, bool least) noexcept
        : board(board), evaluation(evaluation), control(control), least(least) {
        // Bound memory by full keys, including the largest wall topologies.
        constexpr std::size_t cap = (2 * 1024 * 1024) / sizeof(Entry);
        constexpr std::size_t count = std::bit_floor(std::min<std::size_t>(8192, cap));
        table.reset(new (std::nothrow) Entry[count]);
        table_mask = count - 1;
    }

    std::uint64_t tt_hits = 0;
    std::uint64_t tt_cutoffs = 0;

    int terminal(int side) const noexcept {
        return terminal_utility(board.counts[side] - board.counts[side ^ 1], least);
    }

    MoveOrder ordered(const Set& moves, int first = no_square) const noexcept {
        if (first != no_square && !moves.has(first)) first = no_square;
        return MoveOrder(moves, first, evaluation.anchors(), evaluation.edges(), least);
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
        Entry* entry = slot(side, depth);
        int first = no_square;
        if (entry && entry->depth && entry->side == side && entry->discs == board.discs) {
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
        bool solved = true;
        auto order = ordered(moves, first);
        for (int square = order.next(); square != no_square; square = order.next()) {
            SearchLine candidate;
            const int value = pvs(square, side, depth, alpha, beta, best == -utility_infinity, candidate);
            if (control.status != complete) return 0;
            solved &= (candidate.flags & solved_line) != 0;
            if (value > best) {
                best = value;
                line.copy(candidate);
            }
            alpha = std::max(alpha, best);
            if (alpha >= beta) break;
        }
        if (!solved) line.flags &= ~solved_line;
        if (entry) {
            entry->discs = board.discs;
            entry->utility = static_cast<std::int16_t>(best);
            entry->square = static_cast<std::int16_t>(line.pv[0]);
            entry->side = static_cast<std::uint8_t>(side);
            entry->depth = static_cast<std::uint8_t>(depth);
            entry->flags = static_cast<std::uint8_t>(line.flags & ~full_pv);
            entry->bound = best <= original_alpha ? upper : best >= beta ? lower : exact;
        }
        return best;
    }
};

template <std::size_t Words>
Status run_midgame(Board<Words>& board, int width, int height, const Byte* walls, int side, bool least,
                   MidgameControl& control, int max_depth, bool fixed, bool all_candidates, int preferred_square,
                   MidgameCheckpoint callback, void* user) noexcept {
    const int original = side;
    auto moves = board.legal(side);
    const auto replies = board.legal(side ^ 1);
    if (control.stop()) return control.status;

    int passed = 0;
    if (!moves.any()) {
        if (!replies.any()) {
            const int diff = board.counts[original] - board.counts[original ^ 1];
            const MidgameSnapshot snapshot{0, 0, 0, 1, terminal_utility(diff, least), 0, 0, nullptr, 0, 0};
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
    const int cap = std::min(max_depth, (board.empty & evaluation.active()).count());
    const int legal_count = moves.count();
    if (cap == 0 || legal_count == 0) return invalid_input;

    MidgameSearch<Words> search(board, evaluation, control, least);
    auto candidates = std::unique_ptr<CandidateLine[]>(new (std::nothrow) CandidateLine[all_candidates ? legal_count : 1]);
    struct Ranked { int square; int utility; int order; };
    auto ranked = std::unique_ptr<Ranked[]>(new (std::nothrow) Ranked[legal_count]);
    if (!candidates || !ranked) return no_memory;
    auto order = search.ordered(moves, preferred_square);
    for (int i = 0; i < legal_count; ++i) ranked[i].square = order.next();

    for (int depth = fixed ? cap : 1; depth <= cap; ++depth) {
        int best = -utility_infinity;
        bool solved = true;
        for (int i = 0; i < legal_count; ++i) {
            if (control.stop()) return control.status;
            SearchLine candidate;
            const int square = ranked[i].square;
            const int value = search.pvs(square, side, depth, all_candidates ? -utility_infinity : best,
                                         utility_infinity, i == 0 || all_candidates, candidate);
            if (control.status != complete) return control.status;
            solved &= (candidate.flags & solved_line) != 0;
            if (all_candidates || value > best) {
                CandidateLine& out = candidates[all_candidates ? i : 0];
                out.square = square;
                out.utility = value;
                out.flags = candidate.flags;
                out.pv_length = candidate.length;
                std::copy_n(candidate.pv.begin(), candidate.length, out.pv.begin());
                std::fill(out.pv.begin() + candidate.length, out.pv.end(), no_square);
            }
            best = std::max(best, value);
            ranked[i] = Ranked{square, value, i};
        }
        if (all_candidates) {
            std::sort(candidates.get(), candidates.get() + legal_count, [](const CandidateLine& left, const CandidateLine& right) {
                return left.utility != right.utility ? left.utility > right.utility : left.square < right.square;
            });
        }
        if (control.stop()) return control.status;
        const MidgameSnapshot snapshot{depth, passed, legal_count, solved ? 1 : 0, best, control.nodes,
                                       static_cast<std::uint32_t>(all_candidates ? legal_count : 1),
                                       candidates.get(), search.tt_hits, search.tt_cutoffs};
        callback(&snapshot, user);
        if (solved || fixed) return complete;
        if (control.stop()) return control.status;
        std::sort(ranked.get(), ranked.get() + legal_count, [](const Ranked& left, const Ranked& right) {
            return left.utility != right.utility ? left.utility > right.utility : left.order < right.order;
        });
    }
    return complete;
}
