"""Bilingual help shared by the home and research screens."""

from collections.abc import Callable

import pygame

from reversi_ex.domain import MODE_DEFINITIONS, Mode

from . import palette
from .widgets import Skin, dialog_panel, distribute, split_layout


def _size_range(mode: Mode) -> str:
    minimum, maximum = MODE_DEFINITIONS[mode].min_size, MODE_DEFINITIONS[mode].max_size
    return f"{minimum[0]}–{maximum[0]}" if minimum != maximum else f"{minimum[0]}×{minimum[1]}"


HELP_TOPICS = {
    "start": (("はじめに", "Getting started"), (
        ("ホームで「通常8×8を始める」を選ぶと、黒を担当し、白のEX Normalと対局できます。",
         "Choose Quick play on the home screen to play Black against EX Normal on a standard 8×8 board."),
        ("対戦相手やルールを選ぶには「対局する」へ。AI対戦、ローカル2人対戦、AI観戦から選べます。",
         "Choose Play a match to set the rules and play against the AI, share this computer with a second player, "
         "or watch two AIs play."),
        ("「研究する」では局面を解析して別の手順を試せます。「盤面を作る」では石や壁を配置し、作った盤面を試遊できます。",
         "Choose Study a position to analyze a position and explore variations. Choose Create a board to place "
         "discs and walls, then play a test match."),
    )),
    "rules": (("基本ルール", "Rules"), (
        ("決まった初期配置で始める対局では黒が先です。縦・横・斜めに並ぶ相手の石を自分の石で挟める空きマスに打ちます。挟んだ石はすべて裏返ります。",
         "Black plays first in matches with a preset opening. Play on an empty square that brackets opposing discs between "
         "your discs in a straight line, including diagonals. All bracketed discs flip."),
        ("壁には打てません。壁や空きマスが途中にある列では、向こう側の石まで挟むことはできません。",
         "Walls cannot hold discs. A wall or an empty square breaks a line of discs."),
        ("打てるマスには目印が出ます。打てるマスがない側は自動でパスし、両方とも打てなくなると終局です。",
         "Markers show legal moves. A player with no legal move passes automatically. The match ends when "
         "neither side can move."),
        ("多数勝利では石が多い側、少数勝利では石が少ない側が勝ちます。同数は引き分けです。少数勝利でも石の挟み方は同じです。",
         "In most-discs play, the side with more discs wins. In fewest-discs play, the side with fewer wins. "
         "Equal counts are a draw. The rules for bracketing discs stay the same."),
    )),
    "modes": (("ゲームモード", "Game modes"), (
        (f"通常（各辺 {_size_range(Mode.NORMAL)}）　壁のない盤面で対局します。",
         f"Normal ({_size_range(Mode.NORMAL)} per side) · Play on a board with no walls."),
        (f"四隅壁（各辺 {_size_range(Mode.CORNER_WALLS)}）　盤面の四隅が壁です。",
         f"Corner walls ({_size_range(Mode.CORNER_WALLS)} per side) · All four corners are walls."),
        (f"少数勝利（各辺 {_size_range(Mode.LEAST)}）　壁のない盤面。石が少ない側の勝ちです。",
         f"Fewest discs ({_size_range(Mode.LEAST)} per side) · No walls. The side with fewer discs wins."),
        (f"リバー（{_size_range(Mode.RIVER64)}固定）　中央の8行だけに打てます。勝利条件は多数勝利です。",
         f"River (fixed {_size_range(Mode.RIVER64)}) · Only the middle eight rows are playable. Most discs wins."),
        (f"サンドボックス（各辺 {_size_range(Mode.SANDBOX)}）　石と壁を配置して試遊します。",
         f"Sandbox ({_size_range(Mode.SANDBOX)} per side) · Place discs and walls, then test your board."),
        (f"ダンジョン（各辺 {_size_range(Mode.DUNGEON)}）　生成器とシード値を選び、壁のある地形を作ります。",
         f"Dungeon ({_size_range(Mode.DUNGEON)} per side) · Choose a generator and seed to build a map with walls."),
        ("「少数勝利」と「リバー」以外では勝利条件を選べます。リバー以外では幅と高さを別々に指定でき、奇数も使えます。",
         "Fewest discs and River have fixed victory rules. All other modes offer a choice. Except in River, "
         "you can set each side separately and use odd sizes."),
    )),
    "ai": (("AIと難易度", "AI and difficulty"), (
        ("EXはすべてのモードで使えます。Egaroucidは壁のない8×8盤面で多数勝利を選んだときに使えます。非終局の局面には石が4枚以上必要です。",
         "EX works in all modes. Egaroucid requires an 8×8 board with no walls and the most-discs victory rule. "
         "Nonterminal positions need at least four discs."),
        ("どちらのエンジンにも6段階の難易度があります。難易度によって探索時間や深さなどの上限が変わります。対戦AIと解析AIは別に設定できます。",
         "Both engines have six difficulty levels. Difficulty changes limits such as search time and depth. "
         "Choose match and analysis profiles independently."),
        ("EXのVery HardとMASTERは、初期設定ではv6ネイティブです。「EXの版を選ぶ」でv3参照版やv5実験版も選べます。",
         "EX defaults to v6 native on Very Hard and MASTER. Use EX versions to select the "
         "v3 reference or v5 experimental version."),
        ("「準備中」はエンジンの起動や評価データの読み込み中です。「思考中」は着手を探索しています。応答を待つ時間には準備時間も含まれます。",
         "Preparing covers engine startup and loading evaluation data. Thinking means the engine is searching "
         "for a move. The time you wait can include both."),
    )),
    "editor": (("盤面を作る", "Board editor"), (
        ("「盤面を作る」を開き、石・壁・空きマスを選んで盤面を編集します。中央に標準の初期配置を置くこともできます。",
         "Open Create a board and paint discs, walls, or empty squares. You can also stamp the standard "
         "opening in the center."),
        ("「試遊」の前に、編集の設定で担当色・開始手番・勝利条件を選びます。開始手番が「担当色から」なら、自分の担当色が先です。",
         "Before choosing Play test, set your color, the first turn, and the victory rule in the editor settings. "
         "Player color as the first-turn setting means your color plays first."),
        ("試遊中に「原稿へ戻る」を選ぶと、試遊を始める前の盤面に戻ります。「局面を編集」は表示中の局面を盤面作成で開きます。",
         "Back to draft restores the board as it was before the test. Edit board opens the position currently "
         "on display in the editor."),
    )),
    "research": (("研究モード", "Study mode"), (
        ("棋譜を移動しても対局の記録は変わりません。候補手の読み筋（PV）を再生し、「分岐を保存」を選ぶと別の手順として研究に残せます。",
         "Browsing the record leaves the original match intact. Play a candidate’s principal variation (PV), "
         "then save it as a branch to keep that variation in the study."),
        ("EX点は推定評価です。Egaroucid方式の石差とは尺度が異なります。勝敗評価（WDL）には、証明できた勝ち・引き分け・負けが表示されます。",
         "EX points are estimates on a different scale from Egaroucid’s disc scores. Win/draw/loss (WDL) "
         "reports a proven outcome."),
        ("確定石差は終局で数えた石差、または最善同士での石差を証明した結果です。手順上の実石差は読み切った一つの手順での石差です。",
         "An exact disc margin is the counted margin at game end or the proven margin with best play. "
         "A resolved line’s actual margin describes that particular line."),
        ("深さは読んだ手の数の目安です。探索完了までの間に、浅い探索で比べた結果を「予備比較」として表示することがあります。解析を止めても、検証済みの途中結果が残る場合があります。",
         "Depth indicates how far the engine searched. A shallow preliminary comparison may appear before "
         "the search finishes. Stopping can leave a verified result from an earlier search step."),
        ("解析AIの設定でエンジンと探索版を確認できます。バックエンドは結果の計算に使った実装を表します。",
         "Open analysis settings to see the engine and search revision. The backend identifies the "
         "implementation that produced the result."),
    )),
    "library": (("保存・ライブラリ", "Save and library"), (
        ("対局で「保存」を選ぶと、ホームの「つづきから」で再開できます。以前の棋譜や保存した盤面・研究は「ライブラリ」から開けます。",
         "Save a match, then choose Resume save on the home screen to continue. Open Library to find "
         "older matches, saved boards, and studies."),
        ("棋譜を一覧から削除しても、「削除済み棋譜」から復元できます。保存した盤面や研究の削除は、確認画面で対象を確かめてから実行してください。",
         "Restore a match removed from the library in Deleted records. Check the confirmation before "
         "deleting a saved board or study."),
        ("研究の「入出力」で、標準棋譜・標準局面・旧EX盤面・Egaroucid棋譜を読み込めます。書き出せる形式は盤面や棋譜によって異なります。",
         "Use the study’s Files tab to import standard transcripts, standard positions, legacy EX boards, "
         "or Egaroucid game files. Available export formats depend on the board and record."),
    )),
    "controls": (("操作方法", "Controls"), (
        ("打ちたいマスをクリックするか、矢印キーで選んでEnterを押します。Tabでボタンと盤面の間を移動し、Shift+Tabで逆方向に移動します。",
         "Play a move by clicking a square, or use the arrow keys and Enter. Tab moves focus between controls "
         "and the board. Shift+Tab moves it backward."),
        ("初期設定ではLで打てるマスを順に選べます。HomeとEndで棋譜の最初と最後へ移動します。これらのキーは「設定」で変更できます。",
         "By default, L cycles through legal moves. Home and End jump to the start and end of the record. "
         "You can change these keys in Settings."),
        ("盤面はホイールで拡大・縮小、中ボタンのドラッグまたはSpaceを押しながらドラッグで移動できます。ミニマップでも移動できます。",
         "Scroll to zoom. Middle-drag or hold Space while dragging to pan. You can also navigate with the minimap."),
        ("対局中のEscは一時停止、画面を重ねて開いているときは閉じる操作です。研究ではAで局面解析、PgUpとPgDnで棋譜を移動、Mで本譜へ戻ります。",
         "Esc pauses a match or closes an open dialog. In study mode, A starts or stops position analysis, "
         "Page Up and Page Down move through the record, and M returns to the main line."),
    )),
}


def draw_help(
    surface: pygame.Surface, skin: Skin, topic: str, select: Callable[[str], None], close: Callable[[], None],
) -> None:
    t = skin.language
    bounds = surface.get_rect().inflate(-72, -72)
    bounds.size = min(1010, bounds.width), min(660, bounds.height)
    bounds.center = surface.get_rect().center
    dialog_panel(surface, skin, bounds, identifier="product-help")
    area = bounds.inflate(-48, -40)
    header, area = split_layout(area, skin.control_height(26, min_height=50), gap=14, vertical=True)
    close_button = pygame.Rect(header.right - 132, header.y, 132, header.height)
    skin.text(surface, t("リバーシEX ヘルプ", "Reversi EX Help"), header.midleft, align="midleft",
              size=26, bold=True, width=header.width - close_button.width - 12)
    skin.button(surface, "home-help-close", t("閉じる", "Close"), close_button, close, shortcut="Esc")

    navigation, body = split_layout(area, 224, gap=30)
    navigation.height = min(navigation.height, len(HELP_TOPICS) * 52 + (len(HELP_TOPICS) - 1) * 6)
    for (key, (label, _)), row in zip(HELP_TOPICS.items(),
                                      distribute(navigation, len(HELP_TOPICS), gap=6, vertical=True)):
        skin.tab(surface, f"help-topic-{key}", t(*label), row, lambda key=key: select(key), selected=topic == key,
                 text_size=14)

    label, paragraphs = HELP_TOPICS[topic]
    heading, body = split_layout(body, skin.font(22, True).get_linesize(), gap=16, vertical=True)
    skin.text(surface, t(*label), heading.topleft, size=22, bold=True, width=heading.width)
    for message in paragraphs:
        label = t(*message)
        height = skin.paragraph_height(label, body.width, size=16)
        row, body = split_layout(body, height, gap=13, vertical=True)
        skin.paragraph(surface, label, row, size=16, color=palette.LIGHT_STONE)
