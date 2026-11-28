"""Home navigation, instructions and shortcuts to saved records."""

from typing import TYPE_CHECKING

import pygame

from reversi_ex import __version__
from reversi_ex.domain import Mode, initial_position

from . import palette
from .board_view import board_preview
from .help_view import draw_help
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
             quick, game.start_standard_match, primary=True, text_size=16,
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
    s.button(surface, "home-help", t("ヘルプ", "Help"), (270, bottom + 25, 158, 44),
             lambda: setattr(game, "home_help_topic", "start"))
    s.button(surface, "home-preferences", t("設定", "Settings"), (440, bottom + 25, 137, 44), game.open_preferences)
    s.button(surface, "home-about", t("リバーシEXについて", "About Reversi EX"),
             (content.right - 275, bottom + 25, 275, 44), lambda: setattr(game, "home_about", True))
    if game.notice:
        s.paragraph(surface, game.notice, pygame.Rect(content.left, bottom + 84, content.width, 54),
                    size=17, color=palette.NOTICE)

    if game.home_help_topic is not None:
        draw_help(surface, s, game.home_help_topic, lambda topic: setattr(game, "home_help_topic", topic),
                  lambda: setattr(game, "home_help_topic", None))
    elif game.home_records is not None:
        _draw_records(surface, game)
    elif game.home_about:
        _draw_about(surface, game)


def _draw_about(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    bounds = pygame.Rect(0, 0, min(900, surface.get_width() - 36), 380)
    bounds.center = surface.get_rect().center
    dialog_panel(surface, s, bounds, identifier="about")
    body = bounds.inflate(-52, -40)
    s.button(surface, "home-about-close", t("閉じる", "Close"), (body.right - 122, body.y, 122, 42),
             lambda: setattr(game, "home_about", False))
    s.text(surface, t("リバーシEX", "Reversi EX"), body.topleft, size=29, bold=True, width=body.width - 144)
    s.text(surface, t(f"バージョン {__version__}", f"Version {__version__}"), (body.x, body.y + 51), size=20)
    for index, description in enumerate((
        t("リバーシEX本体 © 2026 yutokure（MIT）", "Reversi EX © 2026 yutokure (MIT)"),
        t("EgaroucidはNyanyanによるリバーシAIです（GPL-3.0以降）。",
          "Egaroucid is a Reversi engine by Nyanyan (GPL-3.0-or-later)."),
        t("ダンジョン生成にYuローグライク由来のコード（MIT）、表示にBIZ UDPゴシック（OFL）を使っています。",
          "Dungeon generation uses code from Yu Roguelike (MIT). The interface uses BIZ UDPGothic (OFL)."),
        t("すべてのライセンスとクレジットは、配布ZIPを展開した先の licenses フォルダーで確認できます。",
          "Find license texts and credits in the licenses folder next to ReversiEX.exe in the extracted ZIP."),
    )):
        s.paragraph(surface, description, pygame.Rect(body.x, body.y + 93 + index * 61, body.width, 61), size=17)


def _draw_records(surface: pygame.Surface, game: "GameUI") -> None:
    game.home_records.draw(surface, game)
