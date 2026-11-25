// Standalone research driver. Build this translation unit instead of linking it into the game.
#include "../native/ex_core/ex_core.cpp"
#include <numeric>
#include <vector>

namespace {
enum RacePolicy { baseline, fixed_eight, race, race_with_revival, timed_race };
struct RaceReport {
    std::int32_t depth, covered, legal, square, utility;
    std::int32_t full_depth, full_square, width, revived, recovered, unstable, deferred;
    std::uint64_t nodes;
    std::array<Word, 64> covered_squares{};
};
using RaceCallback = void (*)(const RaceReport*, void*);

struct Observer {
    RaceCallback callback;
    void* user;
    RaceReport last{};

    void publish(int depth, int count, int legal, int move, int utility, std::uint64_t nodes) {
        last.depth = depth;
        last.covered = count;
        last.legal = legal;
        last.square = move;
        last.utility = utility;
        last.nodes = nodes;
        if (count == legal) {
            last.full_depth = depth;
            last.full_square = move;
        }
        callback(&last, user);
    }
};

void full_search_checkpoint(const MidgameSnapshot* s, void* user) {
    auto& out = *static_cast<Observer*>(user);
    out.publish(s->depth, s->legal_count, s->legal_count,
                s->candidate_count ? s->candidates[0].square : no_square, s->root_utility, s->nodes);
}

struct Choice {
    int square;
    int shallow;
    int second = -utility_infinity;
};

// All values compared to choose the move come from the same placement depth.
// Metadata describes covered moves; a full-width depth is still a heuristic horizon.
template<std::size_t Words>
Status select_move(Board<Words>& board, int width, int height, const Byte* walls, int side, bool least,
                   int max_depth, RacePolicy policy, MidgameControl& control, Observer& out) {
    const auto full = [&] {
        return run_midgame(board, width, height, walls, side, least, control, max_depth, false, false, 0,
                           no_square, full_search_checkpoint, &out, EndgameMode::adaptive);
    };
    // A legal move occupies a distinct empty square. The empty bound avoids
    // duplicate move generation for ordinary late-game and small positions.
    if (policy == baseline || board.empty.count() < 80) return full();
    const auto moves = board.legal(side);
    const int count = moves.count();
    if (count < 80) return full();
    auto both = moves;
    both |= board.legal(side ^ 1);
    EvaluationV3<Words> evaluation(board, width, height, walls, both, least, control.token);
    MidgameSearch<Words> search(board, evaluation, control, least, 0);
    auto initial = search.ordered(moves);
    std::vector<Choice> choices;
    choices.reserve(count);
    auto score = [&](int square, int depth, int low, int high) {
        SearchLine line;
        return search.pvs(square, side, depth, low, high, true, line);
    };
    search.new_depth();
    for (int i = 0; i < count; ++i) {
        if (control.stop()) return control.status;
        const int square = initial.next();
        choices.push_back({square, score(square, 1, -utility_infinity, utility_infinity), -utility_infinity});
    }
    if (control.stop()) return control.status;
    std::stable_sort(choices.begin(), choices.end(), [](const Choice& a, const Choice& b) {
        return a.shallow > b.shallow;
    });
    out.publish(1, count, count, choices.front().square, choices.front().shallow, control.nodes);
    if (max_depth == 1) return complete;

    // Cluster width is measured in the current evaluator's points. A tie-filled
    // root retains more candidates than one with a separated leader.
    const int spread = choices[count / 4].shallow - choices[3 * count / 4].shallow;
    const int band = std::clamp(spread / 4, 4, 64);
    const int close = static_cast<int>(std::count_if(choices.begin(), choices.end(), [&](const Choice& c) {
        return c.shallow >= choices.front().shallow - band;
    }));
    int k = policy == fixed_eight ? 8 : std::clamp(static_cast<int>(std::sqrt(count)) + close / 4, 8, 64);
    out.last.width = k;
    std::vector<int> leaders(k);
    std::iota(leaders.begin(), leaders.end(), 0);
    auto better = [&](int a, int b) {
        return choices[a].second != choices[b].second ? choices[a].second > choices[b].second : a < b;
    };
    int incumbent = 0;
    const bool recover = policy == race_with_revival || policy == timed_race;
    if (policy != fixed_eight) {
        search.new_depth();
        const auto probe_start = Clock::now();
        for (int id = 0; id < k; ++id) {
            if (control.stop()) return control.status;
            const int square = choices[id].square;
            choices[id].second = score(square, 2, -utility_infinity, utility_infinity);
            out.last.covered_squares[square / 64] |= Word{1} << (square % 64);
            if (id == 3 && policy == timed_race) {
                const auto now = Clock::now();
                const auto cost = (now - probe_start) / 4;
                const auto left = control.deadline - now;
                if (cost.count() > 0 && cost * (count - 4) > left) {
                    // Four exact probes give a conservative cost forecast. Under
                    // pressure, defer outside challenges to the next common depth.
                    out.last.deferred = 1;
                    k = std::clamp(static_cast<int>(left / cost / 8), 4, k);
                    out.last.width = k;
                    leaders.resize(k);
                }
            }
        }
        std::sort(leaders.begin(), leaders.end(), better);
        if (control.stop()) return control.status;
        out.publish(2, k, count, choices[leaders[0]].square, choices[leaders[0]].second, control.nodes);
        for (int id = k; !out.last.deferred && id < count; ++id) {
            if (control.stop()) return control.status;
            const int threshold = choices[leaders.back()].second;
            // Later shallow ranks lose ties, so only strict improvements
            // need an exact second-ply score to enter the top k.
            const int trial = score(choices[id].square, 2, threshold, threshold + 1);
            if (control.status != complete) return control.status;
            if (trial <= threshold) continue;
            choices[id].second = score(choices[id].square, 2, -utility_infinity, utility_infinity);
            if (control.status != complete) return control.status;
            leaders.back() = id;
            std::sort(leaders.begin(), leaders.end(), better);
        }
        incumbent = leaders.front();
        out.last.revived = static_cast<int>(std::count_if(leaders.begin(), leaders.end(), [k](int id) { return id >= k; }));
        out.last.unstable = out.last.revived * 2 >= k;
        if (control.stop()) return control.status;
        if (!out.last.deferred)
            out.publish(2, count, count, choices[incumbent].square, choices[incumbent].second, control.nodes);
    }

    // Reserve slots for odd/even reversals between the two shallow horizons.
    // Recovered challengers are inserted into the next depth's candidate order.
    if (recover) {
        for (int id = 0; id < k / 3; ++id) {
            if (std::find(leaders.begin(), leaders.end(), id) == leaders.end()) leaders.push_back(id);
        }
    }
    int cursor = 0;
    for (int depth = policy == fixed_eight ? 2 : 3; depth <= max_depth; ++depth) {
        search.new_depth();
        std::vector<bool> done(count);
        out.last.covered_squares.fill(0);
        int best = -utility_infinity;
        int covered = 0;
        int winner = incumbent;
        auto consider = [&](int id) {
            if (done[id] || control.stop()) return;
            done[id] = true;
            SearchLine line;
            const int value = search.pvs(choices[id].square, side, depth, best, utility_infinity, covered == 0, line);
            if (control.status != complete) return;
            ++covered;
            const int square = choices[id].square;
            out.last.covered_squares[square / 64] |= Word{1} << (square % 64);
            if (value > best) { best = value; winner = id; }
        };
        consider(incumbent);
        for (int id : leaders) consider(id);
        if (control.stop()) return control.status;
        if (!recover || !out.last.unstable)
            out.publish(depth, covered, count, choices[winner].square, best, control.nodes);
        if (recover) {
            // If half the previous shortlist changed at depth two, complete
            // every root before starting a deeper iteration. Otherwise rotate
            // a disjoint batch of outside candidates at the common depth.
            const int batch = out.last.unstable ? count : std::min(count, covered + std::max(k, count / 8));
            const int provisional = winner;
            for (int i = 0; i < count && covered < batch; ++i) {
                consider(cursor);
                cursor = (cursor + 1) % count;
                if (control.stop()) return control.status;
            }
            if (winner != provisional) {
                ++out.last.recovered;
                // Bound the pool and preserve a revived incumbent.
                if (std::find(leaders.begin(), leaders.end(), winner) == leaders.end()) leaders.back() = winner;
            }
            out.publish(depth, covered, count, choices[winner].square, best, control.nodes);
        }
        incumbent = winner;
    }
    return complete;
}
} // namespace

// No all-candidate, proof or fixed-depth ABI: this entry only produces
// research best-move estimates. The caller passes a *remaining* wall allowance.
REX_EXPORT int exf_wide_move(int width, int height, const Byte* walls, const Byte* stones, int side, int least,
                             int max_depth, int policy, std::uint64_t remaining_us, RaceCallback callback,
                             void* user) noexcept {
    if (!callback || !remaining_us || remaining_us > 60'000'000 || policy < 0 || policy > 4 ||
        max_depth < 1 || max_depth > max_midgame_depth || least < 0 || least > 1) return invalid_input;
    MidgameControl control{Clock::now() + std::chrono::microseconds(remaining_us), 0, nullptr};
    Observer observer{callback, user};
    observer.last.full_square = no_square;
    return with_board(width, height, walls, stones, side, [&](auto& board) -> int {
        try {
            return select_move(board, width, height, walls, side - 1, least != 0, max_depth,
                               static_cast<RacePolicy>(policy), control, observer);
        } catch (const std::bad_alloc&) {
            return no_memory;
        }
    });
}
