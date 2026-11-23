// Exercise the extracted upstream JSON writer without the Siv3D GUI.
#include <bit>
#include <codecvt>
#include <filesystem>
#include <fstream>
#include <locale>
#include <stdexcept>

#include "console/lib/json.hpp"
#include "engine/engine_all.hpp"

struct String : std::u32string {
    using std::u32string::u32string;
    String(const std::u32string& text) : std::u32string(text) {}

    bool isEmpty() const { return empty(); }

    String substr(size_t offset = 0, size_t length = npos) const {
        return std::u32string::substr(offset, length);
    }

    String replaced(std::u32string_view from, std::u32string_view to) const {
        String result = *this;
        size_t offset = 0;
        while ((offset = result.find(from, offset)) != npos) {
            result.replace(offset, from.size(), to);
            offset += to.size();
        }
        return result;
    }
};

std::string utf8(std::u32string_view text) {
    std::wstring_convert<std::codecvt_utf8<char32_t>, char32_t> conversion;
    return conversion.to_bytes(text.data(), text.data() + text.size());
}

String Format(int number) {
    const auto digits = std::to_string(number);
    return {digits.begin(), digits.end()};
}

class JSON {
    nlohmann::json data = nlohmann::json::object();

    struct Slot {
        nlohmann::json& value;

        Slot operator[](std::u32string_view key) {
            return {value[utf8(key)]};
        }

        void operator=(const String& text) { value = utf8(text); }

        template<class Number>
        void operator=(Number number) { value = number; }
    };

public:
    Slot operator[](std::u32string_view key) { return {data[utf8(key)]}; }

    void save(const String& filename) const {
        std::ofstream out(utf8(filename), std::ios::binary);
        out.exceptions(std::ios::badbit | std::ios::failbit);
        out << data.dump(2) << '\n';
    }
};

namespace FileSystem {
void CreateDirectories(const String& path) {
    std::filesystem::create_directories(utf8(path));
}
}

// The writer updates the unrelated summary CSV after writing the fixture JSON.
struct CSV {
    explicit CSV(const String&) {}
    template<class... Fields> void writeRow(const Fields&...) {}
};
void save_csv_escaped(const CSV&, const String&) {}

#include "fixture_upstream.hpp"

bool play(std::vector<History_elem>& history, int policy) {
    Board board = history.back().board;
    if ((board.get_legal() & (uint64_t{1} << policy)) == 0) {
        throw std::logic_error("The fixture driver selected an illegal move.");
    }
    int turn = history.back().player ^ 1;
    Flip flip;
    calc_flip(&flip, &board, policy);
    board.move_board(&flip);
    const bool pass = board.get_legal() == 0 && !board.is_end();
    if (pass) {
        board.pass();
        turn ^= 1;
    }
    history.back().next_policy = policy;
    History_elem next;
    next.set(board, turn, GRAPH_IGNORE_VALUE, -1, policy, -1, "");
    history.push_back(next);
    return pass;
}

int main() {
    bit_init();
    mobility_init();
    flip_init();
    last_flip_init();

    std::vector<History_elem> history(1);
    int forced_passes = 0;
    while (const uint64_t legal = history.back().board.get_legal()) {
        forced_passes += play(history, HW2_M1 - std::countl_zero(legal));
    }
    if (forced_passes == 0 || !history.back().board.is_end() || history.size() < 23) {
        throw std::logic_error("The fixed driver must reach a forced pass and a terminal board.");
    }
    game_save_helper::save_game_to_file(
        U"./", U"forced-pass", U"黒田", U"White ♙", U"固定ソース\nforced pass", history, U"2026-10-30"
    );

    std::vector<History_elem> edited(history.begin() + 17, history.begin() + 21);
    edited.front().policy = -1;
    edited.front().is_random_generated_position = true;
    game_save_helper::save_game_to_file(
        U"./", U"edited-start", U"黒", U"白", U"途中からの局面", edited, U"2026-10-31"
    );

    // Replay the official GUI operation probe's published input independently.
    std::vector<History_elem> probe(1);
    constexpr std::string_view transcript = "f5d6c3d3";
    for (size_t i = 0; i < transcript.size(); i += 2) {
        const int x = transcript[i] - 'a', y = transcript[i + 1] - '1';
        play(probe, HW2_M1 - (y * HW + x));
    }
    game_save_helper::save_game_to_file(
        U"./", U"gui-probe-mirror", U"Black 日本語", U"White 中文", U"memo, comma\n日本語と中文", probe, U"2000-01-02"
    );
}
