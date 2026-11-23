// SPDX-License-Identifier: GPL-3.0-or-later
#include <algorithm>
#include <iostream>
#include <string>

#include "console/lib/json.hpp"
#include "engine/engine_all.hpp"

#ifndef HAS_NO_AVX2
#error This build is the RX01 Generic bridge.
#endif

namespace {
using nlohmann::json;

void send(const json& message) {
    std::cout << message.dump() << std::endl;
}

void error(const json& job_id, const char* code) {
    send({{"event", "error"}, {"job_id", job_id}, {"code", code}});
}

bool initialize() {
    thread_pool.resize(0);
    bit_init();
    mobility_init();
    flip_init();
    last_flip_init();
    endsearch_init();
#if USE_MPC_PRE_CALCULATION
    mpc_init();
#endif
    move_ordering_init();
    if (!hash_init(DEFAULT_HASH_LEVEL, "") || !transposition_table.resize(DEFAULT_HASH_LEVEL)) {
        error(nullptr, "hash_initialization_failed");
        return false;
    }
    stability_init();
    if (!evaluate_init("resources/eval.egev2", "resources/eval_move_ordering_end.egev", false)) {
        error(nullptr, "eval_initialization_failed");
        return false;
    }
    if (!book_init("resources/book.egbk3", false)) {
        error(nullptr, "book_initialization_failed");
        return false;
    }
    send({{"event", "ready"}, {"protocol", 1}, {"engine_id", "egaroucid"},
          {"engine_version", "0c1b84ef12829b68b6d178deb35e2630e7ab5a18"},
          {"cpu_target", "Generic"}, {"levels", {1, 3, 18}}, {"book_loaded", true}});
    return true;
}

json legal_moves(uint64_t legal) {
    json moves = json::array();
    for (int idx = HW2 - 1; idx >= 0; --idx) {
        if (legal & (1ULL << idx)) {
            moves.push_back(idx_to_coord(idx));
        }
    }
    return moves;
}

Search_result run_level(Board board, int level, bool use_book, uint64_t legal) {
    if (use_book) {
        return ai(board, level, true, 0, false, false);
    }
    // ai_common looks up the book even when use_book is false.
    bool is_mid_search;
    int depth;
    uint_fast8_t mpc_level;
    get_level(level, board.n_discs() - 4, &is_mid_search, &depth, &mpc_level);
    bool searching = true;
    return tree_search_legal(board, -SCORE_MAX, SCORE_MAX, depth, mpc_level, false,
                             legal, false, TIME_LIMIT_INF, THREAD_ID_NONE, &searching);
}

bool search_stage(const json& job_id, Board board, int player, int level, bool use_book) {
    send({{"event", "started"}, {"job_id", job_id}, {"level", level}, {"book", use_book}});
    const uint64_t legal = board.get_legal();
    const Search_result result = run_level(board, level, use_book, legal);
    if (!is_valid_policy(result.policy) || !(legal & (1ULL << result.policy))
            || !is_valid_score(result.value)) {
        error(job_id, "search_failed");
        return false;
    }

    const bool from_book = result.level == LEVEL_TYPE_BOOK;
    Flip flip;
    calc_flip(&flip, &board, result.policy);
    board.move_board(&flip);
    const int next_player = player ^ 1;
    std::string next_board = board.to_str(next_player).substr(0, HW2);
    for (char& cell : next_board) {
        cell = cell == 'X' ? 'B' : cell == 'O' ? 'W' : '.';
    }

    send({{"event", "completed"}, {"job_id", job_id},
          {"profile", {{"method", "level_capped"}, {"level", level}, {"book", use_book}}},
          {"move", idx_to_coord(result.policy)}, {"after_board", next_board},
          {"after_turn", next_player == BLACK ? "B" : "W"},
          {"depth", result.depth < 0 ? json(nullptr) : json(result.depth)},
          {"mpc_percent", result.probability},
          {"score", {{"kind", "egaroucid_disc_difference"}, {"unit", "disc"},
                     {"policy", "winner_gets_empties"}, {"perspective", "side_to_move"},
                     {"value", result.value}, {"source", from_book ? "book" : "search"},
                     {"bound", "unreported"}}}});
    return true;
}

void handle(const json& request, const std::string& op, const json& job_id) {
    const bool analyze = op == "analyze";
    if (!analyze && op != "inspect") {
        error(job_id, "unsupported_operation");
        return;
    }
    const auto cells = request.value("board", std::string{});
    const auto turn = request.value("turn", std::string{});
    if (request.size() != (analyze ? 5 : 4) || job_id.is_null()) {
        error(job_id, "invalid_request");
        return;
    }
    if (cells.size() != HW2 || cells.find_first_not_of(".BW") != std::string::npos
            || (turn != "B" && turn != "W")) {
        error(job_id, "invalid_position");
        return;
    }

    Board board(cells + turn);
    const uint64_t legal = board.get_legal();
    if (!analyze) {
        send({{"event", "position"}, {"job_id", job_id}, {"legal_moves", legal_moves(legal)}});
        return;
    }
    const auto& level = request.at("level");
    if (!level.is_number_integer() || (level != 1 && level != 3 && level != 18)) {
        error(job_id, "unsupported_level");
        return;
    }
    if (!legal) {
        error(job_id, board.is_end() ? "terminal_position" : "pass_required");
        return;
    }
    if (board.n_discs() < 4) {
        error(job_id, "outside_eval_domain");
        return;
    }

    const int target = level.get<int>();
    const int player = turn == "B" ? BLACK : WHITE;
    transposition_table.init();
    // A shallow, independently completed stage can survive process recovery.
    if (target == 18) {
        if (!search_stage(job_id, board, player, 1, false)) {
            return;
        }
        transposition_table.init();
    }
    if (search_stage(job_id, board, player, target, target == 18)) {
        send({{"event", "done"}, {"job_id", job_id}});
    }
}
} // namespace

int main() {
    if (!initialize()) {
        return 1;
    }
    std::string line;
    while (std::getline(std::cin, line)) {
        json job_id = nullptr;
        try {
            const auto request = json::parse(line);
            if (request.contains("job_id") && request["job_id"].is_string()) {
                const auto& id = request["job_id"].get_ref<const std::string&>();
                if (!id.empty() && id.size() <= 128) {
                    job_id = id;
                }
            }
            const auto op = request.value("op", std::string{});
            if (op == "shutdown" && request.size() == 1) {
                send({{"event", "bye"}});
                return 0;
            }
            handle(request, op, job_id);
        } catch (const json::exception&) {
            error(job_id, "invalid_request");
        }
    }
    return 0;
}
