// Reversi EX Generic board, exact-search and midgame-search core.
#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <new>
#include <system_error>
#include <thread>

#if defined(_WIN32)
#define REX_EXPORT extern "C" __declspec(dllexport)
#else
#define REX_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {
using Byte = std::uint8_t;
using Word = std::uint64_t;
using Clock = std::chrono::steady_clock;
constexpr int max_exact_empties = 24;
constexpr int max_pv = 2 * max_exact_empties + 1;
constexpr int no_square = -1;
constexpr int infinity = 4097;

enum Status { complete, timeout, node_limit, ineligible, invalid_input, cancelled, no_memory };

struct ExactReply {
    std::int32_t score;
    std::uint32_t pv_length;
    std::uint64_t nodes;
    std::array<std::int32_t, max_pv> pv;
};

template <std::size_t Words>
struct Bits {
    std::array<Word, Words> words{};

    void set(int square) noexcept { words[square / 64] |= Word{1} << (square % 64); }
    void clear(int square) noexcept { words[square / 64] &= ~(Word{1} << (square % 64)); }
    bool has(int square) const noexcept { return (words[square / 64] >> (square % 64)) & Word{1}; }
    bool operator==(const Bits&) const noexcept = default;

    bool any() const noexcept {
        for (Word word : words) {
            if (word != 0) return true;
        }
        return false;
    }

    int count() const noexcept {
        int total = 0;
        for (Word word : words) total += std::popcount(word);
        return total;
    }

    int take_first() noexcept {
        for (std::size_t index = 0; index < Words; ++index) {
            Word& word = words[index];
            if (word != 0) {
                const int square = static_cast<int>(index * 64) + std::countr_zero(word);
                word &= word - 1;
                return square;
            }
        }
        return no_square;
    }

    Bits operator&(const Bits& other) const noexcept {
        Bits result;
        for (std::size_t i = 0; i < Words; ++i) result.words[i] = words[i] & other.words[i];
        return result;
    }

    Bits& operator|=(const Bits& other) noexcept {
        for (std::size_t i = 0; i < Words; ++i) words[i] |= other.words[i];
        return *this;
    }

    Bits& operator^=(const Bits& other) noexcept {
        for (std::size_t i = 0; i < Words; ++i) words[i] ^= other.words[i];
        return *this;
    }

    Bits shift(int delta) const noexcept {
        Bits result;
        const unsigned distance = delta > 0 ? delta : -delta;
        const std::size_t offset = distance / 64;
        const unsigned shift = distance % 64;
        for (std::size_t i = 0; i + offset < Words; ++i) {
            if (delta > 0) {
                result.words[i + offset] |= words[i] << shift;
                if (shift && i + offset + 1 < Words) {
                    result.words[i + offset + 1] |= words[i] >> (64 - shift);
                }
            } else {
                result.words[i] |= words[i + offset] >> shift;
                if (shift && i + offset + 1 < Words) {
                    result.words[i] |= words[i + offset + 1] << (64 - shift);
                }
            }
        }
        return result;
    }
};

template <std::size_t Words>
class Board {
    using Set = Bits<Words>;
    struct Direction {
        int delta{};
        // Source cells with 1, 2, 4, 8, 16 or 32 playable steps in this direction.
        std::array<Set, 6> paths;
    };
    std::array<Direction, 8> directions;

public:
    std::array<Set, 2> discs;
    std::array<int, 2> counts{};
    Set empty;
    int squares;

    Board(int width, int height, const Byte* walls, const Byte* stones) noexcept : squares(width * height) {
        constexpr int dx[] = {1, -1, 0, 0, 1, 1, -1, -1};
        constexpr int dy[] = {0, 0, 1, -1, 1, -1, 1, -1};
        for (int cell = 0; cell < squares; ++cell) {
            if (walls[cell]) continue;
            if (!stones[cell]) {
                empty.set(cell);
            } else {
                const int side = stones[cell] - 1;
                discs[side].set(cell);
                ++counts[side];
            }
        }
        for (std::size_t i = 0; i < directions.size(); ++i) {
            Direction& ray = directions[i];
            ray.delta = dx[i] + dy[i] * width;
            for (int y = 0; y < height; ++y) {
                const int next_y = y + dy[i];
                if (next_y < 0 || next_y >= height) continue;
                for (int x = 0; x < width; ++x) {
                    const int next_x = x + dx[i];
                    if (next_x < 0 || next_x >= width) continue;
                    const int cell = y * width + x;
                    if (!walls[cell] && !walls[cell + ray.delta]) ray.paths[0].set(cell);
                }
            }
            int stride = ray.delta;
            for (std::size_t j = 1; j < ray.paths.size(); ++j) {
                const Set& previous = ray.paths[j - 1];
                ray.paths[j] = previous & previous.shift(-stride);
                if (!ray.paths[j].any()) break;
                stride *= 2;
            }
        }
    }

    Set legal(int side) const noexcept {
        Set result;
        if (counts[side] == 0 || counts[side ^ 1] == 0 || !empty.any()) return result;
        const Set& own = discs[side];
        const Set& other = discs[side ^ 1];
        for (const Direction& ray : directions) {
            const Set& source = ray.paths[0];
            Set span = (own & source).shift(ray.delta) & other;
            if (!span.any()) continue;
            Set packed = other;
            int stride = ray.delta;
            for (const Set& path : ray.paths) {
                Set expanded = span;
                expanded |= (span & path).shift(stride) & packed;
                if (expanded == span) break;
                span = expanded;
                packed = packed & (packed & path).shift(stride);
                stride *= 2;
            }
            result |= (span & source).shift(ray.delta);
        }
        return result & empty;
    }

    Set advance(const Set& bits, std::size_t dir) const noexcept {
        const Direction& ray = directions[dir];
        return (bits & ray.paths[0]).shift(ray.delta);
    }

    Set flips(int side, int square) const noexcept {
        Set result;
        if (!empty.has(square)) return result;
        const Set& own = discs[side];
        const Set& other = discs[side ^ 1];
        for (const Direction& ray : directions) {
            if (!ray.paths[0].has(square)) continue;
            int cell = square + ray.delta;
            if (!other.has(cell)) continue;
            Set captured;
            do {
                captured.set(cell);
                if (!ray.paths[0].has(cell)) break;
                cell += ray.delta;
                if (own.has(cell)) {
                    result |= captured;
                    break;
                }
            } while (other.has(cell));
        }
        return result;
    }

    int play(int side, int square, const Set& flips) noexcept {
        const int count = flips.count();
        empty.clear(square);
        discs[side].set(square);
        discs[side] |= flips;
        discs[side ^ 1] ^= flips;
        counts[side] += count + 1;
        counts[side ^ 1] -= count;
        return count;
    }

    void undo(int side, int square, const Set& flips, int count) noexcept {
        empty.set(square);
        discs[side].clear(square);
        discs[side] ^= flips;
        discs[side ^ 1] ^= flips;
        counts[side] -= count + 1;
        counts[side ^ 1] += count;
    }
};

struct Variation {
    std::array<std::int32_t, max_pv> squares{};
    std::uint32_t length = 0;

    void prepend(int square, const Variation& tail) noexcept {
        squares[0] = square;
        length = tail.length + 1;
        for (std::uint32_t i = 0; i < tail.length; ++i) squares[i + 1] = tail.squares[i];
    }
};

template <std::size_t Words>
class ExactSearch {
    Board<Words>& board;
    const Clock::time_point deadline;
    const std::uint64_t limit;
    const bool least;
    const bool wdl;

    int terminal(int side) const noexcept {
        const int difference = board.counts[side] - board.counts[side ^ 1];
        const int utility = least ? -difference : difference;
        return wdl ? (utility > 0) - (utility < 0) : utility;
    }

public:
    std::uint64_t nodes = 0;
    Status status = complete;

    ExactSearch(Board<Words>& board, Clock::time_point deadline, std::uint64_t limit,
                bool least, bool wdl) noexcept
        : board(board), deadline(deadline), limit(limit), least(least), wdl(wdl) {}

    int visit(int side, int alpha, int beta, bool previous_pass, Variation& pv) noexcept {
        if (limit && nodes >= limit) {
            status = node_limit;
            return 0;
        }
        const unsigned clock_interval = Words <= 2 ? 32 : 8;
        if (nodes % clock_interval == 0 && Clock::now() >= deadline) {
            status = timeout;
            return 0;
        }
        ++nodes;
        auto moves = board.legal(side);
        int square = moves.take_first();
        if (square == no_square) {
            if (previous_pass || !board.empty.any()) return terminal(side);
            Variation tail;
            const int score = -visit(side ^ 1, -beta, -alpha, true, tail);
            if (tail.length != 0) pv.prepend(no_square, tail);
            return score;
        }
        int best = -infinity;
        while (square != no_square) {
            const auto flips = board.flips(side, square);
            const int count = board.play(side, square, flips);
            Variation tail;
            const int value = -visit(side ^ 1, -beta, -alpha, false, tail);
            board.undo(side, square, flips, count);
            if (status != complete) return 0;
            if (value > best) {
                best = value;
                pv.prepend(square, tail);
            }
            if (best >= beta) break;
            if (best > alpha) alpha = best;
            square = moves.take_first();
        }
        return best;
    }
};

template <std::size_t Words, typename Run>
int prepare(int width, int height, const Byte* walls, const Byte* stones, Run& run) noexcept {
    Board<Words> board(width, height, walls, stones);
    return run(board);
}

template <typename Run>
int with_board(int width, int height, const Byte* walls, const Byte* stones, int side, Run run) noexcept {
    if (!walls || !stones || width < 4 || width > 64 || height < 4 || height > 64 || side < 1 || side > 2) {
        return invalid_input;
    }
    const int squares = width * height;
    for (int cell = 0; cell < squares; ++cell) {
        if (walls[cell] > 1 || stones[cell] > 2 || (walls[cell] && stones[cell])) return invalid_input;
    }
    if (squares <= 64) return prepare<1>(width, height, walls, stones, run);
    if (squares <= 128) return prepare<2>(width, height, walls, stones, run);
    if (squares <= 256) return prepare<4>(width, height, walls, stones, run);
    if (squares <= 512) return prepare<8>(width, height, walls, stones, run);
    if (squares <= 1024) return prepare<16>(width, height, walls, stones, run);
    if (squares <= 2048) return prepare<32>(width, height, walls, stones, run);
    return prepare<64>(width, height, walls, stones, run);
}

template <std::size_t Words>
void copy_bits(const Bits<Words>& bits, int squares, Word* output) noexcept {
    for (int i = 0; i < (squares + 63) / 64; ++i) output[i] = bits.words[i];
}

#include "evaluation_v3.inl"
#include "midgame.inl"
} // namespace

REX_EXPORT int rex_core_version() noexcept { return 1; }

REX_EXPORT int rex_core_search_version() noexcept { return 1; }

REX_EXPORT void* rex_core_create_cancel() noexcept {
    return new (std::nothrow) std::atomic_bool{false};
}

REX_EXPORT void rex_core_request_cancel(void* token) noexcept {
    if (token) static_cast<std::atomic_bool*>(token)->store(true, std::memory_order_relaxed);
}

REX_EXPORT void rex_core_destroy_cancel(void* token) noexcept {
    delete static_cast<std::atomic_bool*>(token);
}

REX_EXPORT int rex_core_search_policy(int width, int height, const Byte* walls, const Byte* stones, int side,
                                      int least, std::uint64_t budget_us, std::uint64_t max_nodes,
                                      int max_depth, int fixed_depth, int all_candidates, int policy_flags,
                                      int preferred_square, void* token, MidgameCheckpoint callback,
                                      void* user) noexcept {
    if (!callback || least < 0 || least > 1 || fixed_depth < 0 || fixed_depth > 1 ||
        all_candidates < 0 || all_candidates > 1 || max_depth < 1 || max_depth > max_midgame_depth ||
        budget_us == 0 || budget_us > 60'000'000 || preferred_square < no_square ||
        (policy_flags & ~midgame_policy_mask) != 0) {
        return invalid_input;
    }
    MidgameControl control{Clock::now() + std::chrono::microseconds(budget_us), max_nodes,
                           static_cast<const std::atomic_bool*>(token)};
    if (control.stop()) return control.status;
    return with_board(width, height, walls, stones, side, [&](auto& board) {
        if (preferred_square >= board.squares) return invalid_input;
        return run_midgame(board, width, height, walls, side - 1, least != 0, control, max_depth,
                           fixed_depth != 0, all_candidates != 0, policy_flags, preferred_square, callback, user);
    });
}

REX_EXPORT int rex_core_search(int width, int height, const Byte* walls, const Byte* stones, int side,
                               int least, std::uint64_t budget_us, std::uint64_t max_nodes,
                               int max_depth, int fixed_depth, int all_candidates, int preferred_square,
                               void* token, MidgameCheckpoint callback, void* user) noexcept {
    return rex_core_search_policy(width, height, walls, stones, side, least, budget_us, max_nodes,
                                  max_depth, fixed_depth, all_candidates, 0, preferred_square, token,
                                  callback, user);
}

REX_EXPORT int rex_core_legal(int width, int height, const Byte* walls, const Byte* stones,
                              int side, Word* output) noexcept {
    if (!output) return invalid_input;
    return with_board(width, height, walls, stones, side, [&](auto& board) {
        copy_bits(board.legal(side - 1), board.squares, output);
        return complete;
    });
}

REX_EXPORT int rex_core_flips(int width, int height, const Byte* walls, const Byte* stones,
                              int side, int square, Word* output) noexcept {
    if (!output) return invalid_input;
    return with_board(width, height, walls, stones, side, [&](auto& board) {
        if (square < 0 || square >= board.squares) return invalid_input;
        copy_bits(board.flips(side - 1, square), board.squares, output);
        return complete;
    });
}

REX_EXPORT int rex_core_exact(int width, int height, const Byte* walls, const Byte* stones, int side,
                              int least, int wdl, std::uint64_t budget_us, std::uint64_t max_nodes,
                              ExactReply* reply) noexcept {
    if (!reply || least < 0 || least > 1 || wdl < 0 || wdl > 1 || budget_us == 0 || budget_us > 60'000'000) {
        return invalid_input;
    }
    const auto deadline = Clock::now() + std::chrono::microseconds(budget_us);
    *reply = ExactReply{};
    return with_board(width, height, walls, stones, side, [&](auto& board) {
        if (board.empty.count() > max_exact_empties) return ineligible;
        ExactSearch search(board, deadline, max_nodes, least != 0, wdl != 0);
        Variation pv;
        const int utility = search.visit(side - 1, -infinity, infinity, false, pv);
        reply->nodes = search.nodes;
        if (search.status != complete) return search.status;
        if (Clock::now() >= deadline) return timeout;
        reply->score = least && !wdl ? -utility : utility;
        reply->pv_length = pv.length;
        reply->pv = pv.squares;
        return complete;
    });
}
