// v3 score semantics shared with ai/evaluation.py. Geometry is fixed at the
// root so that scores within this search share one context.
template <std::size_t Words>
class EvaluationV3 {
protected:
    using Set = Bits<Words>;
    const Board<Words>& board;
    const bool least;
    const std::atomic_bool* stop;
    Set active_cells;
    Set row_playable;
    int rows = 0;
    std::array<Set, 4> axis_edges{};
    Set anchor_cells;
    Set edge_cells;
    int capacity;
    int disc_capacity;
    int frozen_margin_black;
    int stable_capacity;
    int late_scale;

    static constexpr std::array<std::array<int, 2>, 4> axes{
        {{{0, 1}}, {{2, 3}}, {{4, 7}}, {{5, 6}}}
    };

    static Set without(const Set& left, const Set& right) noexcept {
        Set result;
        for (std::size_t i = 0; i < Words; ++i) result.words[i] = left.words[i] & ~right.words[i];
        return result;
    }

    static int normalized(int difference, int denominator, int weight) noexcept {
        // C++ integer division truncates toward zero, as v3 does explicitly.
        return difference * weight / denominator;
    }

    static bool stopped(const std::atomic_bool* cancelled) noexcept {
        return cancelled && cancelled->load(std::memory_order_relaxed);
    }

    static Set active_area(int width, int height, const Byte* walls, Set roots,
                           const std::atomic_bool* cancelled) noexcept {
        Set visited = roots;
        // Flood the union of the components touching a root legal square.
        // A cell queue traverses long narrow corridors in linear time.
        std::array<std::uint16_t, Words * 64> pending;
        std::size_t written = 0;
        for (int cell = roots.take_first(); cell != no_square; cell = roots.take_first()) {
            pending[written++] = static_cast<std::uint16_t>(cell);
        }
        for (std::size_t index = 0; index < written; ++index) {
            if (index % 64 == 0 && stopped(cancelled)) return {};
            const int cell = pending[index];
            const int x = cell % width;
            const int y = cell / width;
            const int first_x = x > 0 ? x - 1 : x;
            const int last_x = x + 1 < width ? x + 1 : x;
            const int first_y = y > 0 ? y - 1 : y;
            const int last_y = y + 1 < height ? y + 1 : y;
            for (int row = first_y; row <= last_y; ++row) {
                for (int column = first_x; column <= last_x; ++column) {
                    const int neighbor = row * width + column;
                    if (walls[neighbor] || visited.has(neighbor)) continue;
                    visited.set(neighbor);
                    pending[written++] = static_cast<std::uint16_t>(neighbor);
                }
            }
        }
        return visited;
    }

    Set neighbors(const Set& cells) const noexcept {
        Set adjacent;
        if constexpr (Words >= 4) {
            if (rows) {
                for (int row = 0; row < rows; ++row) {
                    const Word center = cells.words[row];
                    const Word above = row ? cells.words[row - 1] : 0;
                    const Word below = row + 1 < rows ? cells.words[row + 1] : 0;
                    const Word columns = above | center | below;
                    adjacent.words[row] = (above | below | (columns << 1) | (columns >> 1)) & row_playable.words[row];
                }
                return adjacent;
            }
        }
        if (cells.any()) {
            for (std::size_t direction = 0; direction < 8; ++direction) {
                adjacent |= board.advance(cells, direction);
            }
        }
        return adjacent;
    }

    int stable_count(const Set& discs, const std::atomic_bool* cancelled) const noexcept {
        Set stable = discs & anchor_cells;
        unsigned rounds = 0;
        while (stable.any()) {
            Set supported = discs;
            for (std::size_t axis = 0; axis < axes.size(); ++axis) {
                Set support = axis_edges[axis];
                support |= board.advance(stable, axes[axis][0]);
                support |= board.advance(stable, axes[axis][1]);
                supported = supported & support;
            }
            if (supported == stable) break;
            stable = supported;
            if (++rounds % 8 == 0 && stopped(cancelled)) return 0;
        }
        return stable.count();
    }

    int min_flips(int side, Set moves, const std::atomic_bool* cancelled) const noexcept {
        int move = moves.take_first();
        if (move == no_square) return 0;
        int smallest = board.counts[0] + board.counts[1];
        unsigned checked = 0;
        while (move != no_square) {
            const int count = board.flips(side, move).count();
            if (count < smallest) smallest = count;
            if (smallest == 1) break;
            if (++checked % 32 == 0 && stopped(cancelled)) return 0;
            move = moves.take_first();
        }
        return smallest;
    }

    int compatible_score(const Set& own, const Set& theirs, const Set& frontier,
                         int discs, int mobility, int occupied) const noexcept {
        const int anchors = (own & anchor_cells).count() - (theirs & anchor_cells).count();
        int exposure = 0;
        int risk = 0;
        Set own_adjacent;
        Set other_adjacent;
        const Set open_anchors = anchor_cells & frontier;
        const bool has_open_anchors = !least && open_anchors.any();
        for (std::size_t direction = 0; direction < 8; ++direction) {
            const Set own_open = board.advance(own, direction) & frontier;
            const Set other_open = board.advance(theirs, direction) & frontier;
            exposure += own_open.count() - other_open.count();
            if (has_open_anchors) risk += (own_open & open_anchors).count() - (other_open & open_anchors).count();
            if (!least) {
                own_adjacent |= own_open;
                other_adjacent |= other_open;
            }
        }
        const int engaged = occupied + 2 * frontier.count();
        const int phase = 3 * occupied / (engaged == 0 ? 1 : engaged);
        if (least) return -(4 + phase) * discs - 50 * anchors + exposure + 8 * mobility;
        const int potential = other_adjacent.count() - own_adjacent.count();
        return (1 + phase) * discs + 24 * anchors - exposure + potential + 8 * mobility - 2 * risk;
    }

public:
    EvaluationV3(const Board<Words>& position, int width, int height, const Byte* walls,
                 const Set& root_legal, bool fewest, const std::atomic_bool* cancelled = nullptr) noexcept
        : board(position), least(fewest), stop(cancelled) {
        Set playable = board.empty;
        playable |= board.discs[0];
        playable |= board.discs[1];
        if constexpr (Words >= 4) {
            if (width == 64) {
                rows = height;
                row_playable = playable;
            }
        }
        if (root_legal.any()) {
            active_cells = playable.count() == width * height
                           ? playable : active_area(width, height, walls, root_legal, cancelled);
        }
        anchor_cells = playable;
        for (std::size_t axis = 0; axis < axes.size(); ++axis) {
            const Set connected = board.advance(playable, axes[axis][0]) & board.advance(playable, axes[axis][1]);
            axis_edges[axis] = without(playable, connected);
            anchor_cells = anchor_cells & axis_edges[axis];
        }
        edge_cells = axis_edges[0];
        edge_cells |= axis_edges[1];
        capacity = active_cells.count();
        const int frozen_black = without(board.discs[0], active_cells).count();
        const int frozen_white = without(board.discs[1], active_cells).count();
        const int total = capacity + frozen_black + frozen_white;
        disc_capacity = total == 0 ? 1 : total;
        frozen_margin_black = normalized(frozen_black - frozen_white, disc_capacity, 200);
        int root_scale = 0;
        while ((root_scale + 1) * (root_scale + 1) <= capacity) ++root_scale;
        stable_capacity = 4 + root_scale;
        late_scale = root_scale < 8 ? 8 : root_scale;
    }

    const Set& active() const noexcept { return active_cells; }
    const Set& anchors() const noexcept { return anchor_cells; }
    const Set& edges() const noexcept { return edge_cells; }

    int score(int side, const Set& own_moves, const Set& other_moves,
              const std::atomic_bool* cancelled = nullptr) const noexcept {
        if (!cancelled) cancelled = stop;
        if (stopped(cancelled)) return 0;
        const Set& own = board.discs[side];
        const Set& other = board.discs[side ^ 1];
        const int discs = board.counts[side] - board.counts[side ^ 1];
        const int own_mobility = own_moves.count();
        const int other_mobility = other_moves.count();
        const int mobility = own_mobility - other_mobility;
        const int total_mobility = 4 + own_mobility + other_mobility;
        const Set empty = board.empty & active_cells;
        const int occupied = capacity - empty.count();
        const int phase = 100 * occupied / (capacity == 0 ? 1 : capacity);
        const Set near_empty = neighbors(empty);
        const int own_exposed = (own & near_empty).count();
        const int other_exposed = (other & near_empty).count();
        const int exposed = own_exposed - other_exposed;
        const int total_exposed = 4 + own_exposed + other_exposed;
        const int fixed = side == 0 ? frozen_margin_black : -frozen_margin_black;
        const int own_stable = stable_count(own & active_cells, cancelled);
        const int other_stable = stable_count(other & active_cells, cancelled);
        const int stable = own_stable - other_stable;
        const int stable_scale = stable_capacity + own_stable + other_stable;

        Set frontier;
        int value;
        if (least) {
            const int own_take = min_flips(side, own_moves, cancelled);
            const int other_take = min_flips(side ^ 1, other_moves, cancelled);
            value = -normalized(discs, disc_capacity, 220 + 6 * phase) - fixed
                    - normalized(stable, stable_scale, 470 + 4 * phase)
                    + normalized(exposed, total_exposed, 350 - 2 * phase)
                    + normalized(mobility, total_mobility, 160 - phase)
                    + normalized(other_take - own_take, 2 + other_take + own_take, 360);
            if (phase > 75) {
                Set occupied_cells = own;
                occupied_cells |= other;
                frontier = neighbors(occupied_cells) & empty;
            }
        } else {
            const Set potential_own = neighbors(other) & empty;
            const Set potential_other = neighbors(own) & empty;
            const int own_potential = potential_own.count();
            const int other_potential = potential_other.count();
            const int anchor_moves = (own_moves & anchor_cells).count() - (other_moves & anchor_cells).count();
            const Set empty_anchors = anchor_cells & empty;
            const Set anchor_neighbors = neighbors(empty_anchors);
            const int anchor_risk = (own & anchor_neighbors).count() - (other & anchor_neighbors).count();
            const Set edge_holes = edge_cells & potential_own & potential_other;
            const int edge_access = (own_moves & edge_holes).count() - (other_moves & edge_holes).count();
            value = normalized(discs, disc_capacity, 35 + 6 * phase * phase / 100) + fixed
                    + normalized(stable, stable_scale, 300 + 6 * phase)
                    - normalized(exposed, total_exposed, 460 - 3 * phase)
                    + normalized(own_potential - other_potential, 4 + own_potential + other_potential, 150)
                    + normalized(mobility, total_mobility, 580 - 3 * phase)
                    + normalized(anchor_moves, 2 + empty_anchors.count(), 390)
                    - normalized(anchor_risk, 2 + anchor_neighbors.count(), 330 - 2 * phase)
                    + normalized(edge_access, 4 + edge_holes.count(), 120);
            frontier = potential_own;
            frontier |= potential_other;
        }
        if (phase > 75) {
            const int late = phase - 75;
            const int compatible = compatible_score(own, other, frontier, discs, mobility, occupied);
            value = (8 * late_scale * value + 32 * late * compatible) / (late_scale * (8 + late));
        }
        constexpr int point_limit = 8191;
        return value < -point_limit ? -point_limit : value > point_limit ? point_limit : value;
    }
};
