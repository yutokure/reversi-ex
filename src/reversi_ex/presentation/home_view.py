"""Home navigation, instructions and shortcuts to saved records."""

from typing import TYPE_CHECKING

import pygame

from reversi_ex.domain import Mode, initial_position

from . import palette
from .board_view import board_preview
from .widgets import dialog_panel, panel

if TYPE_CHECKING:
    from .game import GameUI


_STARTING_POSITION = initial_position(Mode.NORMAL)
RECORDS_PER_PAGE = 5


def draw_home(surface: pygame.Surface, game: "GameUI", pointer: tuple[int, int]) -> None:
    s = game.skin
    t = s.language
    s.begin(pointer)
    surface.fill(palette.BACKGROUND)
    pygame.draw.rect(surface, palette.ACCENT, (68, 79, 5, 48), border_radius=2)
    s.text(surface, t("リバーシEX", "Reversi EX"), (88, 67), size=49, bold=True)

    for index, (key, label, description, action) in enumerate((
        ("home-play", t("対局する", "Play a match"),
         t("AI対戦・ローカル2人・AI観戦", "Play the AI, play locally, or watch two AIs"), game.open_setup),
        ("home-study", t("研究する", "Study a position"),
         t("局面を解析して候補手や分岐を試す", "Analyze a position and explore variations"), game.show_study),
        ("home-editor", t("盤面を作る", "Create a board"),
         t("石や壁を配置して、作った盤面で試遊する", "Place discs and walls, then test your board"), game.open_editor),
    )):
        y = 173 + index * 121
        s.button(surface, key, label, (68, y, 492, 59), action, primary=index == 0, text_size=25)
        s.text(surface, description, (68, y + 66), size=18, color=palette.TEXT_MUTED, width=492)

    panel(surface, (621, 144, 580, 474))
    surface.blit(board_preview(_STARTING_POSITION, (548, 442)), (637, 160))

    if game.has_match:
        s.button(surface, "home-current", t("現在の対局へ戻る", "Return to current match"),
                 (68, 549, 238, 42), game.show_match)
    if game.has_saved_match:
        s.button(surface, "home-continue", t("つづきから", "Continue saved match"),
                 (322 if game.has_match else 68, 549, 238, 42), game.load)

    pygame.draw.line(surface, palette.SEPARATOR, (68, 648), (1201, 648))
    s.button(surface, "home-records", t("棋譜と研究", "Records and studies"),
             (68, 673, 190, 44), game.open_home_records)
    s.button(surface, "home-help", t("遊び方", "How to play"), (270, 673, 158, 44),
             lambda: setattr(game, "home_help", True))
    s.button(surface, "home-preferences", t("設定", "Settings"), (440, 673, 137, 44), game.open_preferences)
    if game.notice:
        s.text(surface, game.notice, (68, 742), size=17, color=palette.NOTICE, width=1133)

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
    s = game.skin
    t = s.language
    records = game.home_records
    dialog_panel(surface, s, (226, 110, 828, 580))
    s.text(surface, t("棋譜と研究", "Records and studies"), (257, 136), size=29, bold=True)
    s.button(surface, "home-records-close", t("閉じる", "Close"), (905, 134, 120, 40),
             lambda: setattr(game, "home_records", None))
    entries = []
    if game.has_saved_match:
        entries.append(("current", t("保存した対局の棋譜", "Record of the saved match"),
                        lambda: game.open_saved_record(game.save_dir / "match.json")))
    for study in records.studies:
        name = study.name or t("無題", "Untitled")
        entries.append((study.document_id, t(f"研究 · {name}", f"Study · {name}"),
                        lambda identity=study.document_id: game.open_home_study(identity)))
    for path, saved in records.matches:
        stamp = saved.strftime("%Y-%m-%d %H:%M:%S")
        entries.append((path.stem, t(f"保存棋譜 · {stamp}", f"Archived match · {stamp}"),
                        lambda path=path: game.open_saved_record(path)))

    start = records.page * RECORDS_PER_PAGE
    for index, (key, label, action) in enumerate(entries[start:start + RECORDS_PER_PAGE]):
        s.button(surface, f"home-record-{key}", label, (257, 204 + index * 61, 768, 48), action)
    if not entries:
        s.text(surface, t("保存された棋譜や研究はありません。", "There are no saved matches or studies yet."),
               (257, 204), size=20, color=palette.TEXT_MUTED)
    if len(entries) > RECORDS_PER_PAGE:
        s.button(surface, "home-records-prev", t("前", "Previous"), (257, 520, 120, 40),
                 lambda: setattr(records, "page", records.page - 1), enabled=records.page > 0)
        s.button(surface, "home-records-next", t("次", "Next"), (905, 520, 120, 40),
                 lambda: setattr(records, "page", records.page + 1), enabled=start + RECORDS_PER_PAGE < len(entries))
    if game.notice:
        s.paragraph(surface, game.notice, pygame.Rect(257, 579, 768, 75), color=palette.NOTICE)
