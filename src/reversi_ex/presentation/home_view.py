"""Home navigation, instructions and shortcuts to saved records."""

from typing import TYPE_CHECKING

import pygame

from reversi_ex.domain import Mode, initial_position

from . import palette
from .board_view import board_preview
from .widgets import dialog_panel, distribute, panel, split_layout

if TYPE_CHECKING:
    from .game import GameUI


_STARTING_POSITION = initial_position(Mode.NORMAL)


def draw_home(surface: pygame.Surface, game: "GameUI", pointer: tuple[int, int]) -> None:
    s = game.skin
    t = s.language
    s.begin(pointer)
    surface.fill(palette.BACKGROUND)
    width, height = surface.get_size()
    pygame.draw.rect(surface, palette.ACCENT, (68, 79, 5, 48), border_radius=2)
    s.text(surface, t("リバーシEX", "Reversi EX"), (88, 67), size=49, bold=True)
    bottom = height - 152
    content = pygame.Rect(68, 144, width - 147, bottom - 174)
    shortcuts, preview = split_layout(content, max(420, content.width * 492 // 1133), gap=61)

    for index, (key, label, description, action) in enumerate((
        ("home-play", t("対局する", "Play a match"),
         t("AI対戦・ローカル2人・AI観戦", "Play the AI, play locally, or watch two AIs"), game.open_setup),
        ("home-study", t("研究する", "Study a position"),
         t("局面を解析して候補手や分岐を試す", "Analyze a position and explore variations"), game.show_study),
        ("home-editor", t("盤面を作る", "Create a board"),
         t("石や壁を配置して、作った盤面で試遊する", "Place discs and walls, then test your board"), game.open_editor),
    )):
        y = 174 + index * 112
        s.button(surface, key, label, (shortcuts.x, y, shortcuts.width, 51), action, text_size=23)
        s.paragraph(surface, description, pygame.Rect(shortcuts.x, y + 57, shortcuts.width, 50), size=16)

    panel(surface, preview)
    picture, quick = split_layout(preview.inflate(-32, -32), preview.height - 98, gap=16, vertical=True)
    surface.blit(board_preview(_STARTING_POSITION, picture.size), picture.topleft)
    s.button(surface, "home-quick", t("通常8×8を始める", "Quick play · standard 8×8"),
             quick, game.start_standard_match, primary=True,
             tooltip=t("黒を担当し、白はEX Normalです。", "Play Black against EX Normal."))

    return_buttons = []
    if game.has_match:
        return_buttons.append(("home-current", t("現在の対局へ", "Current match"), game.show_match))
    if game.has_saved_match:
        return_buttons.append(("home-continue", t("つづきから", "Resume save"), game.load))
    if return_buttons:
        for bounds, (key, caption, action) in zip(
            distribute((shortcuts.x, bottom - 106, shortcuts.width, 49), len(return_buttons)), return_buttons,
        ):
            s.button(surface, key, caption, bounds, action)

    pygame.draw.line(surface, palette.SEPARATOR, (content.left, bottom), (content.right, bottom))
    s.button(surface, "home-records", t("ライブラリ", "Library"),
             (68, bottom + 25, 190, 44), game.open_home_records)
    s.button(surface, "home-help", t("遊び方", "How to play"), (270, bottom + 25, 158, 44),
             lambda: setattr(game, "home_help", True))
    s.button(surface, "home-preferences", t("設定", "Settings"), (440, bottom + 25, 137, 44), game.open_preferences)
    if game.notice:
        s.paragraph(surface, game.notice, pygame.Rect(content.left, bottom + 84, content.width, 54),
                    size=17, color=palette.NOTICE)

    if game.home_help:
        _draw_help(surface, game)
    elif game.home_records is not None:
        _draw_records(surface, game)


def _draw_help(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    dialog_panel(surface, s, (246, 150, 788, 500))
    s.text(surface, t("遊び方", "How to play"), (277, 176), size=29, bold=True)
    s.button(surface, "home-help-close", t("閉じる", "Close"), (882, 173, 121, 40),
             lambda: setattr(game, "home_help", False))
    for index, message in enumerate((
        t("黒から交互に石を置きます。相手の石を自分の石で挟むと、挟んだ石が裏返ります。",
          "Black plays first. Bracket one or more opposing discs with your own discs to flip them."),
        t("置けるマスに目印がつきます。置けなければパスし、両方が置けなくなると終局です。",
          "Markers show legal moves. A player with no move passes. The game ends when neither can play."),
        t("通常は石の多い側が勝ちます。少数勝利では石の少ない側が勝ちます。",
          "The player with the most discs wins in standard play. Fewest discs wins in the least-discs mode."),
        t("マウスか矢印キーでマスを選び、クリックまたは Enter で着手します。Esc でポーズ。",
          "Select a square with the mouse or arrow keys. Click or press Enter to play. Esc pauses the match."),
    )):
        s.paragraph(surface, message, pygame.Rect(278, 244 + 87 * index, 723, 72), size=20)


def _draw_records(surface: pygame.Surface, game: "GameUI") -> None:
    game.home_records.draw(surface, game)
