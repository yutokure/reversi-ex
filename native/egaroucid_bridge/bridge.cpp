// SPDX-License-Identifier: GPL-3.0-or-later
#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <iostream>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>

#ifdef HAS_NO_AVX2
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#endif

#include "console/lib/json.hpp"
#include "engine/engine_all.hpp"

#if !defined(_WIN64) || !defined(__x86_64__)
#error The bridge targets Windows x86-64.
#endif
#if !defined(HAS_NO_AVX2) && !(defined(__AVX2__) && defined(__BMI__) && defined(__BMI2__) && defined(__POPCNT__))
#error The SIMD bridge requires the AVX2, BMI, BMI2, and POPCNT compiler flags.
#endif

namespace {
using nlohmann::json;
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
constexpr int levels[] = {1, 3, 6, 10, 18};
constexpr int max_pv_length = 12;
constexpr int protocol = 3;
constexpr char engine_version[] = "0c1b84ef12829b68b6d178deb35e2630e7ab5a18";
#ifdef HAS_NO_AVX2
constexpr char cpu_target[] = "Generic";

bool supports_avx2() {
    // Windows checks usable AVX2, including OS support for the AVX register state.
    // GCC's -mavx2 also allows the earlier SSE extensions listed here.
    return IsProcessorFeaturePresent(PF_AVX2_INSTRUCTIONS_AVAILABLE)
        && __builtin_cpu_supports("avx2")
        && __builtin_cpu_supports("sse3") && __builtin_cpu_supports("ssse3")
        && __builtin_cpu_supports("sse4.1") && __builtin_cpu_supports("sse4.2")
        && __builtin_cpu_supports("bmi") && __builtin_cpu_supports("bmi2")
        && __builtin_cpu_supports("popcnt");
}
#else
constexpr char cpu_target[] = "AVX2";
#endif
std::mutex output_mutex;

void send(const json& message) {
    std::lock_guard lock(output_mutex);
    std::cout << message.dump() << std::endl;
}

void error(const json& job_id, const char* code) {
    send({{"event", "error"}, {"job_id", job_id}, {"code", code}});
}

const char* load_book() {
    return book_init("resources/book.egbk3", false) ? nullptr : "book_initialization_failed";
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
    return true;
}

enum class Stop { none, timeout, cancelled };

struct Job {
    std::string id;
    Clock::time_point deadline;
    std::atomic<Stop> reason{Stop::none};
    std::atomic_bool finished{false};

    void stop(Stop why) {
        Stop expected = Stop::none;
        reason.compare_exchange_strong(expected, why);
        global_searching.store(false);
    }

    bool running() {
        if (Clock::now() >= deadline) {
            stop(Stop::timeout);
        }
        return reason.load() == Stop::none;
    }
};

struct Profile {
    int level; // Zero is the bridge's time-iterative mode.
    bool use_book;
    bool timed() const { return level == 0; }

    json to_json() const {
        return {{"method", timed() ? "time_iterative" : "level_capped"},
                {"level", timed() ? json(nullptr) : json(level)}, {"book", use_book},
                {"book_accuracy", use_book ? json(0) : json(nullptr)}};
    }
};

struct Evaluation {
    int move;
    int value;
    int depth;
    double mpc;
    bool from_book;
    bool exact;

    json score() const {
        return {{"kind", "egaroucid_disc_difference"}, {"unit", "disc"},
                {"policy", "winner_gets_empties"}, {"perspective", "side_to_move"},
                {"value", value}, {"source", from_book ? "book" : "search"},
                {"bound", exact ? "exact" : "unreported"}};
    }

    json depth_json() const { return depth < 0 ? json(nullptr) : json(depth); }
    json mpc_json() const { return from_book ? json(nullptr) : json(mpc); }
};

using Evaluations = std::vector<Evaluation>;

Board child_board(Board board, int move) {
    Flip flip;
    calc_flip(&flip, &board, move);
    board.move_board(&flip);
    return board;
}

bool is_legal(uint64_t legal, int move) {
    return is_valid_policy(move) && (legal & (1ULL << move));
}

json legal_moves(uint64_t legal) {
    json moves = json::array();
    for (int idx = HW2 - 1; idx >= 0; --idx) {
        if (is_legal(legal, idx)) {
            moves.push_back(idx_to_coord(idx));
        }
    }
    return moves;
}

json continuation(Job& job, Board board, const Evaluation& eval) {
    json pv = json::array({{{"move", idx_to_coord(eval.move)},
                            {"source", eval.from_book ? "book" : "search"}}});
    board = child_board(board, eval.move);
    const int limit = eval.from_book ? max_pv_length : std::min(max_pv_length, eval.depth);
    for (int n = 1; n < limit && job.running(); ++n) {
        uint64_t legal = board.get_legal();
        if (!legal) {
            board.pass();
            legal = board.get_legal();
            if (!legal) {
                break;
            }
        }
        int move;
        if (eval.from_book) {
            move = book.get_specified_best_move(&board, legal).policy;
        } else {
            int lower = -SCORE_MAX, upper = SCORE_MAX, depth;
            uint_fast8_t mpc;
            uint_fast8_t moves[N_TRANSPOSITION_MOVES] = {MOVE_UNDEFINED, MOVE_UNDEFINED};
            transposition_table.get_info(board, &lower, &upper, moves, &depth, &mpc);
            move = moves[0];
        }
        if (!is_legal(legal, move)) {
            break;
        }
        pv.push_back({{"move", idx_to_coord(move)}, {"source", eval.from_book ? "book" : "tt"}});
        board = child_board(board, move);
    }
    return pv;
}

bool publish(Job& job, Board board, int player, Profile profile, const Evaluations& evaluations,
             bool all_candidates, bool preliminary = false) {
    Evaluation root = evaluations.front();
    if (all_candidates && std::any_of(evaluations.begin(), evaluations.end(),
                                      [](const auto& eval) { return !eval.exact; })) {
        root.exact = false;
    }
    json candidates = json::array();
    for (const auto& eval : evaluations) {
        if (!job.running()) {
            return false;
        }
        candidates.push_back({{"move", idx_to_coord(eval.move)}, {"score", eval.score()},
                              {"depth", eval.depth_json()}, {"mpc_percent", eval.mpc_json()},
                              {"pv", continuation(job, board, eval)}});
    }
    const int next_player = player ^ 1;
    std::string after = child_board(board, root.move).to_str(next_player).substr(0, HW2);
    for (char& cell : after) {
        cell = cell == 'X' ? 'B' : cell == 'O' ? 'W' : '.';
    }
    if (!job.running()) {
        return false;
    }
    send({{"event", "completed"}, {"job_id", job.id}, {"profile", profile.to_json()},
          {"move", idx_to_coord(root.move)}, {"after_board", after},
          {"after_turn", next_player == BLACK ? "B" : "W"}, {"depth", root.depth_json()},
          {"mpc_percent", root.mpc_json()}, {"score", root.score()},
          {"all_candidates", all_candidates}, {"preliminary", preliminary}, {"candidates", candidates}});
    return true;
}

Evaluation describe(const Search_result& result, uint_fast8_t mpc) {
    return {result.policy, result.value, result.depth, SELECTIVITY_PERCENTAGE[mpc], false,
            result.is_end_search && mpc == MPC_100_LEVEL};
}

// Accuracy zero selects the best book value (the upstream RNG only breaks
// equal-value ties). Use the same root acceptance gate as ai_common. Once
// accepted, ai_common excludes known links from its out-of-book comparison.
Evaluations book_moves(Board board, uint64_t legal, uint64_t& outside) {
    outside = legal;
    Evaluations moves;
    const Book_value accepted = book.get_random(&board, 0, legal);
    if (!is_legal(legal, accepted.policy) || !is_valid_score(accepted.value)) {
        return moves;
    }
    for (const Book_value& link : book.get_all_moves_with_value(&board)) {
        if (is_legal(outside, link.policy) && is_valid_score(link.value)) {
            moves.push_back({link.policy, link.value, -1, 0, true, false});
            outside &= ~(1ULL << link.policy);
        }
    }
    return moves;
}

void rank(Evaluations& evaluations, int preferred_move = -1) {
    std::sort(evaluations.begin(), evaluations.end(), [preferred_move](const auto& left, const auto& right) {
        if (left.value != right.value) {
            return left.value > right.value;
        }
        if (left.move == preferred_move || right.move == preferred_move) {
            return left.move == preferred_move && right.move != preferred_move;
        }
        // Under accuracy zero, a search must improve on a tied book value.
        if (left.from_book != right.from_book) {
            return left.from_book;
        }
        return left.move > right.move; // a1 first, in row-major order.
    });
}

bool evaluate_iteration(Job& job, Board board, uint64_t outside, int depth, uint_fast8_t mpc,
                        const std::vector<Clog_result>& clogs, Evaluations& moves) {
    const bool end_search = depth == HW2 - board.n_discs();
    bool searching = true;
    for (; outside && job.running(); outside &= outside - 1) {
        const int move = first_bit(&outside);
        Search search(&board, mpc, false, false);
        search.thread_id = THREAD_ID_NONE;
        const auto [value, policy] = first_nega_scout_legal(
            &search, -SCORE_MAX, SCORE_MAX, depth, end_search, clogs, 1ULL << move,
            tim(), &searching);
        if (!job.running() || policy != move || !is_valid_score(value)) {
            return false;
        }
        moves.push_back({move, value, depth, SELECTIVITY_PERCENTAGE[mpc], false,
                         end_search && mpc == MPC_100_LEVEL});
    }
    return job.running();
}

// Normal/book-off can finish a complete one-ply comparison before clearing the
// previous job's large TT. These are the pinned search's depth-zero leaves and
// wipeout shortcut. Neither the values nor their one-move PV reads the TT.
bool normal_checkpoint(Job& job, Board board, int player, Profile profile) {
    int target_depth;
    bool midgame;
    uint_fast8_t mpc;
    get_level(profile.level, board.n_discs() - 4, &midgame, &target_depth, &mpc);
    if (target_depth <= 1) {
        return true;
    }
    Evaluations moves;
    Search search(&board, MPC_100_LEVEL, false, false);
    for (uint64_t legal = board.get_legal(); legal && job.running(); legal &= legal - 1) {
        const int move = first_bit(&legal);
        Flip flip;
        calc_flip(&flip, &board, move);
        const bool wipeout = flip.flip == board.opponent;
        search.move(&flip);
        const int value = wipeout ? SCORE_MAX : -mid_evaluate_diff(&search);
        search.undo(&flip);
        moves.push_back({move, value, 1, 100, false, false});
    }
    if (!job.running() || moves.empty()) {
        return false;
    }
    rank(moves);
    return publish(job, board, player, profile, moves, true, true);
}

bool capped(Job& job, Board board, int player, Profile profile) {
    const uint64_t legal = board.get_legal();
    uint64_t outside = legal;
    Evaluations moves = profile.use_book ? book_moves(board, legal, outside) : Evaluations{};
    int depth;
    bool midgame;
    uint_fast8_t mpc;
    get_level(profile.level, board.n_discs() - 4, &midgame, &depth, &mpc);
    if (profile.level == 18 && outside && depth > 1) {
        // Keep a completed shallow comparison available during a long capped search.
        Evaluations shallow = moves;
        if (!evaluate_iteration(job, board, outside, 1, MPC_100_LEVEL, {}, shallow)) {
            return false;
        }
        rank(shallow);
        if (!publish(job, board, player, profile, shallow, true, true)) {
            return false;
        }
    }
    bool searching = true; // Local to this search thread.
    int preferred_move = -1;
    if (outside == legal) {
        const auto root = describe(tree_search_legal(board, -SCORE_MAX, SCORE_MAX, depth, mpc,
                                                     false, legal, false, TIME_LIMIT_INF,
                                                     THREAD_ID_NONE, &searching), mpc);
        if (!job.running() || !is_legal(legal, root.move) || !is_valid_score(root.value)) {
            return false;
        }
        if (pop_count_ull(legal) == 1) {
            return publish(job, board, player, profile, {root}, true);
        }
        preferred_move = root.move;
        if (!publish(job, board, player, profile, {root}, false)) {
            return false;
        }
    }
    for (; outside && job.running(); outside &= outside - 1) {
        const int move = first_bit(&outside);
        const auto eval = describe(tree_search_legal(board, -SCORE_MAX, SCORE_MAX, depth, mpc,
                                                     false, 1ULL << move, false, TIME_LIMIT_INF,
                                                     THREAD_ID_NONE, &searching), mpc);
        if (!job.running() || eval.move != move || !is_valid_score(eval.value)) {
            return false;
        }
        moves.push_back(eval);
    }
    if (!job.running()) {
        return false;
    }
    rank(moves, preferred_move);
    return publish(job, board, player, profile, moves, true);
}

bool time_iterative(Job& job, Board board, int player, Profile profile) {
    uint64_t outside = board.get_legal();
    const Evaluations known = profile.use_book ? book_moves(board, outside, outside) : Evaluations{};
    if (!outside) {
        Evaluations moves = known;
        rank(moves);
        return publish(job, board, player, profile, moves, true);
    }

    int depth = 1;
    uint_fast8_t mpc = MPC_100_LEVEL;
    const int empties = HW2 - board.n_discs();
    bool searching = true;
    uint64_t clog_nodes = 0;
    std::vector<Clog_result> clogs;
    while (job.running()) {
        Evaluations moves = known;
        if (!evaluate_iteration(job, board, outside, depth, mpc, clogs, moves)) {
            return false;
        }
        rank(moves);
        if (!publish(job, board, player, profile, moves, true)) {
            return false;
        }
        if (depth == empties && mpc == MPC_100_LEVEL) {
            return true;
        }
        if (depth == 1) {
            // Publish a cheap first iteration before the fixed engine's clog presearch.
            clogs = first_clog_search(board, &clog_nodes, CLOG_SEARCH_MAX_DEPTH, outside, &searching);
        }
        // Follow the pinned timed search's depth and selectivity progression.
        if (depth >= empties - IDSEARCH_ENDSEARCH_PRESEARCH_OFFSET_TIMELIMIT) {
            if (depth < empties) {
                depth = empties;
                mpc = MPC_74_LEVEL;
            } else {
                ++mpc;
            }
        } else {
            depth += depth <= 15 && depth < empties - 3 ? 3 : 1;
            if (depth > 13) {
                mpc = MPC_74_LEVEL;
            }
        }
    }
    return false;
}

void run_job(Job& job, Board board, int player, Profile profile, bool clear_tt) {
    bool complete = false;
    try {
        {
            std::jthread timer([&job](std::stop_token stopped) {
                std::mutex mutex;
                std::condition_variable_any alarm;
                std::unique_lock lock(mutex);
                alarm.wait_until(lock, stopped, job.deadline, [] { return false; });
                if (!stopped.stop_requested()) {
                    job.stop(Stop::timeout);
                }
            });
            send({{"event", "started"}, {"job_id", job.id}, {"profile", profile.to_json()}});
            const bool ready = profile.level != 6 || normal_checkpoint(job, board, player, profile);
            if (ready && clear_tt && job.running()) {
                transposition_table.init();
            }
            complete = ready && job.running() && (profile.timed()
                ? time_iterative(job, board, player, profile) : capped(job, board, player, profile));
        }
    } catch (const std::exception&) {
        complete = false;
    }
    // All search work and the deadline watcher are finished before this notification.
    job.finished.store(true);
    const auto reason = job.reason.load();
    if (reason != Stop::none || complete) {
        const char* status = reason == Stop::cancelled ? "cancelled"
            : reason == Stop::timeout ? "timeout" : "complete";
        send({{"event", "done"}, {"job_id", job.id}, {"status", status}});
    } else {
        error(job.id, "search_failed");
    }
}

std::string job_id_from(const json& request) {
    if (!request.contains("job_id") || !request["job_id"].is_string()) {
        return {};
    }
    const auto& id = request["job_id"].get_ref<const std::string&>();
    return id.size() <= 128 ? id : std::string{};
}

bool supported_level(const json& level) {
    return level.is_number_integer()
        && std::any_of(std::begin(levels), std::end(levels), [&](int value) { return level == value; });
}
} // namespace

int main(int argc, char** argv) {
#ifdef HAS_NO_AVX2
    if (argc == 2 && std::string_view(argv[1]) == "--supports-avx2") {
        if (!supports_avx2()) {
            return 1;
        }
        std::cout << "egaroucid-avx2-supported\n";
        return 0;
    }
#endif
    std::string line;
    if (argc == 2 && std::string_view(argv[1]) == "--verify-assets") {
        send({{"event", "verify_assets"}, {"protocol", protocol}, {"engine_version", engine_version}});
        if (!std::getline(std::cin, line)) {
            return 0;
        }
        if (json::parse(line, nullptr, false) != json{{"op", "initialize"}}) {
            error(nullptr, "invalid_request");
            return 1;
        }
    }
    // Startup has its own parent watchdog. Load book only for book-enabled jobs.
    if (!initialize()) {
        return 1;
    }
    send({{"event", "ready"}, {"protocol", protocol}, {"engine_id", "egaroucid"},
          {"search_revision", "egaroucid-bridge-r2"},
          {"engine_version", engine_version},
          {"cpu_target", cpu_target}, {"levels", levels}, {"time_iterative", true}});
    bool book_loaded = false;
    bool searched = false;
    std::unique_ptr<Job> job;
    std::thread worker;
    while (std::getline(std::cin, line)) {
        const auto received = Clock::now();
        std::string id;
        try {
            const auto request = json::parse(line);
            id = job_id_from(request);
            const json reply_id = id.empty() ? json(nullptr) : json(id);
            const auto op = request.value("op", std::string{});
            if (op == "shutdown" && request.size() == 1) {
                if (worker.joinable()) {
                    if (!job->finished.load()) {
                        job->stop(Stop::cancelled);
                    }
                    worker.join();
                }
                send({{"event", "bye"}});
                return 0;
            }
            if (op == "cancel" && request.size() == 2 && !id.empty()) {
                if (job && job->id == id && !job->finished.load()) {
                    job->stop(Stop::cancelled);
                }
                continue;
            }
            if (op == "prepare" && request.size() == 3 && !id.empty() && request.at("book").is_boolean()) {
                if (job && !job->finished.load()) {
                    error(id, "busy");
                } else if (request["book"] == true && !book_loaded) {
                    if (const char* code = load_book()) {
                        error(id, code);
                    } else {
                        book_loaded = true;
                        send({{"event", "prepared"}, {"job_id", id}, {"book", true}});
                    }
                } else {
                    send({{"event", "prepared"}, {"job_id", id}, {"book", request["book"]}});
                }
                continue;
            }
            const bool analyze = op == "analyze";
            if (!analyze && op != "inspect") {
                error(reply_id, "unsupported_operation");
                continue;
            }
            if (id.empty() || request.size() != (analyze ? 8 : 4)
                    || (analyze && (!request.contains("book") || !request["book"].is_boolean()))) {
                error(reply_id, "invalid_request");
                continue;
            }
            const auto cells = request.value("board", std::string{});
            const auto turn = request.value("turn", std::string{});
            if (cells.size() != HW2 || cells.find_first_not_of(".BW") != std::string::npos
                    || (turn != "B" && turn != "W")) {
                error(id, "invalid_position");
                continue;
            }
            Board board(cells + turn);
            const uint64_t legal = board.get_legal();
            if (!analyze) {
                send({{"event", "position"}, {"job_id", id}, {"legal_moves", legal_moves(legal)}});
                continue;
            }
            if (job && !job->finished.load()) {
                error(id, "busy");
                continue;
            }
            if (worker.joinable()) {
                worker.join();
            }
            const auto& level = request.at("level");
            const auto method = request.value("method", std::string{});
            if (method != "level_capped" && method != "time_iterative") {
                error(id, "unsupported_search_mode");
                continue;
            }
            if ((method == "level_capped" && !supported_level(level))
                    || (method == "time_iterative" && !level.is_null())) {
                error(id, "unsupported_level");
                continue;
            }
            const int target = level.is_null() ? 0 : level.get<int>();
            const Profile profile{target, request["book"].get<bool>()};
            if (profile.use_book && target != 0 && target != 18) {
                error(id, "unsupported_book_policy");
                continue;
            }
            if (profile.use_book && !book_loaded) {
                error(id, "book_initialization_failed");
                continue;
            }
            if (!legal) {
                error(id, board.is_end() ? "terminal_position" : "pass_required");
                continue;
            }
            if (board.n_discs() < 4) {
                error(id, "outside_eval_domain");
                continue;
            }
            const auto& budget = request.at("budget_ms");
            if (!budget.is_number_integer() || budget < 1 || budget > INT32_MAX) {
                error(id, "invalid_budget");
                continue;
            }
            job = std::make_unique<Job>();
            job->id = id;
            job->deadline = received + std::chrono::milliseconds(budget.get<int>());
            global_searching.store(true);
            worker = std::thread(run_job, std::ref(*job), board, turn == "B" ? BLACK : WHITE,
                                 profile, searched);
            searched = true;
        } catch (const json::exception&) {
            error(id.empty() ? json(nullptr) : json(id), "invalid_request");
        }
    }
    if (worker.joinable()) {
        if (!job->finished.load()) {
            job->stop(Stop::cancelled);
        }
        worker.join();
    }
    return 0;
}
