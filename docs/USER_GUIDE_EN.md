# Reversi EX 1.0.0 user guide

[日本語マニュアル](USER_GUIDE.md) · [Bilingual glossary](PRODUCT_TERMS.md)

## Start your first match

Reversi EX runs on Windows 10 or 11 on an x64 PC. The download includes the required runtimes. You can play offline after extracting it.

1. Download `ReversiEX-v1.0.0-windows-x64.zip` under **Assets**. The Generic ZIP uses the generic CPU builds of the native engines only. The recommended ZIP includes Generic and AVX2 and selects at runtime. [Version 1.0.0](https://github.com/yutokure/reversi-ex/releases/tag/v1.0.0)
2. Extract the entire ZIP. Open `ReversiEX.exe` in the extracted `ReversiEX` folder and keep `_internal` beside it.
3. If the screen is in Japanese, select **設定** → **画面と音** and choose **English** under **言語**. Choose **Quick play · standard 8×8**. You play Black against EX Normal. Click a marked square to place a disc.
4. Select **Save** to keep an unfinished match. Next time, choose **Resume save** on the home screen.

On the home screen, **Help** explains the rules and controls. **About Reversi EX** shows the version and license information.

Bracket opposing discs in a straight line with one of your existing discs and the new one. The line can be horizontal, vertical, or diagonal. Walls block placement and bracketing. Black moves first in a regular match. A player with no legal move passes automatically. The match ends when neither player can move. Ties are draws.

## Game modes

Choose **Play a match** on the home screen to set up a match against the AI, a two-player match on the same PC, or a match between two AIs. Where the size can change, you can choose width and height separately, including odd numbers. Select the displayed number and press `Enter` to apply it or `Esc` to cancel the edit. The plus and minus controls are also available.

| Mode | Size (width × height) | Rule and layout |
| --- | --- | --- |
| Normal | Each side 4–32, default 8×8 | Most or fewest discs. No walls. |
| Corner walls | Each side 6–32, default 8×8 | Most or fewest discs. All four corners are walls. |
| Fewest discs | Each side 6–32, default 8×8 | The player with fewer discs wins. No walls. |
| River | Fixed at 64×32 | Most discs. Only the middle eight rows are playable. |
| Sandbox | Each side 4–64, default 8×8 | Most or fewest discs. Create a board before playing. |
| Dungeon | Each side 8–40, default 16×16 | Most or fewest discs. The game generates the layout at match start. |

In Dungeon, use **Tools** → **New map** to generate another layout with the same settings. **Map details** shows the seed and generator used.

## AI and difficulty

EX works with walls, rectangular boards up to 64×64, and either victory rule. Egaroucid supports wall-free 8×8 positions under most-disc rules, including compatible boards made in the editor. A nonterminal position needs at least four discs for Egaroucid to search it. Egaroucid does not support requests to maximize the exact margin under actual-disc scoring. You can choose different engines for Black, White, and analysis. In Study, select the current difficulty in **Analysis** to open engine settings. If Egaroucid is unavailable, **Use EX** switches the analysis engine directly.

| Difficulty | EX search budget | Egaroucid search budget |
| --- | ---: | ---: |
| Very Easy | 0.1 s | 0.1 s, Lv1 |
| Easy | 0.2 s | 0.2 s, Lv3 |
| Normal | 0.4 s | 0.4 s, Lv6 |
| Hard | 1.2 s | 1.2 s, Lv10 |
| Very Hard | 2.4 s | 2.4 s, Lv18 |
| MASTER | 3, 6, or 10 s (default 6) | 1, 3, or 10 s (default 3) |

Start with Normal and adjust as you play. Difficulty names describe settings within each engine. At Very Hard and MASTER, EX defaults to Native EX v6. **EX versions** lets you choose the EX v3 reference or EX v5 trial profile. If the native EX backend is unavailable, EX may use its Python backend. The move record and study results identify the search revision and backend actually used. An engine may need extra time to start and load its assets before it searches.

## Create, test, and study a board

Choose **Create a board**. Place black or white discs and walls with the drawing tools, or use **Stamp opening** to place the four starting discs. In the **Board** tab, set the size, your color, the first turn, and the victory rule. The **Player color** option for **First turn** starts with your chosen color. If that color cannot move, it passes automatically. If neither player can move, edit the discs or empty squares before starting a play test.

Choose **Play test** when the board is ready. **Tools** → **Back to draft** restores your original board and editing history. **Edit board** opens the position currently on screen. If it replaces the draft, **Undo** restores the previous draft.

Choose **Study a position** on the home screen. To study a match, choose **Open in study**. In a narrow window, use **Study**, or find **Open in study** under **Details**. In **Study this match**, choose **New study from current record** or select a saved study.

In **Analysis**, use **Analyze** for the selected position or **Full** for the move record. Select a candidate to see its principal variation (PV). **Branch** saves a variation. Use **Timeline** to navigate the game and **Tree** to review variations or add notes. Stopping the analysis keeps completed work when available. Preliminary or partial results can cover fewer moves. A completed search can still return an estimate.

EX points and Egaroucid's disc-margin scale measure different things. Check the scoring method and whose perspective the analysis shows. Under actual-disc scoring, an exact margin comes from counting the discs at the end of a match or a search that proves the optimal final margin. A proven win, draw, or loss (WDL) can leave the margin unknown. If you play a displayed PV to the end and count the discs, that gives the margin for that line. [Bilingual glossary](PRODUCT_TERMS.md)

## Save and share

Your files are stored in `%LOCALAPPDATA%\ReversiEX`. Enter that path in File Explorer. Close the app and copy the whole folder to back up settings, matches, studies, boards, and EXP before an update. Extract the new ZIP into its own folder and open the new executable.

- Choose **Save** in a match to keep it. Use **Resume save** for the latest checkpoint or **Library** → **Records** to browse other saved matches. When reviewing earlier positions during a match, select **Last** in the bottom **Moves** row to get back to live play.
- Choose **Save** in the editor to name a board. Open it later in the editor or under **Boards** in the home library.
- Choose **Save study** to keep the main line, branches, and notes. Use **Studies** in the home library or the research **Library** tab to reopen them. **Clear values** in **Files** clears analysis data and preserves the study.
- Use **Deleted records** → **Restore record** to put a removed match back in the library. The match history needed by other studies or play tests and any EXP already earned remain stored. Back up boards and studies before deleting them.

To import a supported file in **Study** → **Files**, place it in the data folder and choose the format. Supported names are `study.rexstudy.json` (or the older `study.json`), `transcript.txt` (standard opening move list), `position.txt` (standard position), `board.txt` (older EX board), and `egaroucid.json` (supported Egaroucid game JSON). Preview the result and choose **Open this study**. Export options include PNG, analysis CSV, and standard position or transcript where supported. The editor can also copy and export legacy `.BW#` boards. Use the Reversi EX study format to keep branches and notes.

## Controls and troubleshooting

| Input | Action |
| --- | --- |
| Click or arrows and `Enter` | Play a disc or draw in the board editor. |
| `Tab` / `Shift`+`Tab` | Move focus between controls. |
| `L` / `Shift`+`L` | Cycle forward or backward through legal moves. |
| `Home` / `End` | Jump to the first or latest move. |
| `Page Up` / `Page Down` | Previous or next position in Study. |
| `Esc` | Close a dialog, pause or resume a match, or clear a preview or stop analysis during Study. |
| `V`, `A`, `M` | In Study, toggle evaluation, toggle position analysis, or return to the main line. |
| `Ctrl`+`Z` / `Ctrl`+`Y` | Undo or redo in the editor. |
| `Space` | Skip the disc-flip animation. Hold it while left-dragging to pan the board. |
| Wheel / middle-button drag | Zoom or pan the board. Click the minimap in Match or Study to move around. |

- **The app does not start.** Check that you extracted the full ZIP and kept `_internal` beside the executable. Download it again from the release page if needed and check it against `SHA256SUMS.txt`. If Windows blocks the launch, check the warning and report it if the source or integrity is uncertain.
- **The AI stops.** Initial preparation can take longer than the search. If EX stops and offers **Retry EX**, retry from that position. If Egaroucid is unavailable, check the reason on screen and choose **Continue with EX** to switch. In Study, stop the active job and restart analysis for that position.
- **A file fails to save or open.** Check for free disk space and write access to the data folder. Keep a backup of any unreadable file before retrying and record the error text.

Reversi EX supports local play. Large boards or a busy CPU can slow down the AI and display. If the EX search budget is too short to evaluate moves on a 64×64 board with many legal moves, EX may return a provisional move. Egaroucid Normal may respond with a depth-one comparison before reaching its target level. [Large-board searches](https://github.com/yutokure/reversi-ex/issues/4) · [Preliminary comparisons](https://github.com/yutokure/reversi-ex/issues/7)

Physical Windows testing for 1.0.0 is pending, including display scaling, IME, and CPUs without AVX2. Include your app version, Windows version, mode, engine, and steps to reproduce when reporting an issue. [Windows build and test records](WINDOWS_DISTRIBUTION.md) · [Report an issue](https://github.com/yutokure/reversi-ex/issues)
