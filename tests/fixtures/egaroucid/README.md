# Egaroucid game JSON test fixtures

The fixed source is [Egaroucid `0c1b84e`](https://github.com/Nyanyan/Egaroucid/commit/0c1b84ef12829b68b6d178deb35e2630e7ab5a18). Its published executable is the Console edition. The public [GUI v7.8.4](https://github.com/Nyanyan/Egaroucid/releases/tag/v7.8.4) is commit `3b1c6ad380209162c2ad07aefe5c1fc6fd8072cb`.

## Public GUI output

`gui-v7.8.4-game-files.json` is the unmodified `document/games/2000_01_02_03_04_05.json` emitted by the public Windows x64 Generic Portable GUI. The upstream `game-files` operation check ran in an isolated directory, wrote transcript `f5d6c3d3` and multilingual test metadata, then reloaded the record and reported success. The fixture was generated during the RX11 verification.

| Artifact | SHA-256 |
| --- | --- |
| Official `Egaroucid_7_8_4_Windows_Generic_Portable.zip` | `3293825c8848996e4da432622e4252f46407de01a06da9e77c21dcd85423b991` |
| Extracted `Egaroucid_7_8_4_Generic_Portable.exe` | `465bde40acb4a3f4b8d20311c45123ae445259df50341817cbbb24ac13555b1f` |
| GUI game JSON fixture | `ad14141bccd7eeb4b5cbb2ee2fd3f99f75d9a0355fbef22a2650b5a790ad19b8` |

Run the upstream probe with the portable executable and a disposable output directory. The fixed checkout provides the probe runner and its empty book asset. The portable application provides its own runtime resources.

```text
python <fixed-checkout>/src/tools/operation_check/gui.py --exe <portable-exe> --resources <fixed-checkout>/bin/resources --case game-files --output-dir <temporary-directory>
```

## Fixed-source harness outputs

| File | Origin | SHA-256 |
| --- | --- | --- |
| `forced-pass.json` | 60 legal moves chosen using the fixed `Board`, four forced passes, and an actual 19–45 terminal board | `7b33f59bbc93e4e5300b8ed2b583320f900911d0069bfc287153215fed8f2c19` |
| `edited-start.json` | A four-position slice of the same history, starting with 21 discs and White to move | `9ee1a901e3a02faaaeec5eb8eedd4c164576dd5c996ffc49e0da9d20247b1905` |

`generate.py` takes the writer, save constants and complete `History_elem` definition from the fixed Git object. The unchanged writer is compiled against that checkout's real `Board` and move generation. `write_game.cpp` supplies deterministic legal play, test names and dates, UTF-32 string methods, and a filesystem and JSON adapter. The adapter uses the checkout's console `nlohmann::json` header and omits the ancillary summary CSV write. These files are writer outputs from a harness with test inputs. The check also feeds the official probe inputs to the fixed writer and compares every decoded JSON value against the unmodified GUI fixture.

The fixed revision and public GUI revision had identical source for the writer, save constants, `History_elem`, the graph sentinel, `board.hpp`, the compared coordinate and color constants, and GUI transcript replay. The writer and save-constant SHA-256 values are `99819b429aa00c0ef52094f839ea6e7f1ed1c8cfd4ba7cf6227be88c541e25a0` and `647c91378e989eef0dcbd2d18f7ababa580318a62820f7569c7d3a3051ea4d9f`. The comparison uses UTF-8 text with LF newlines and trims trailing whitespace from extracted fragments.

Run the comparison and regeneration check with Python 3.13 and GCC 14.2. Supply a read-only checkout at the fixed SHA and an optional directory containing the five source files from the public GUI commit in their original relative locations.

```text
python tests/fixtures/egaroucid/generate.py <fixed-checkout> --gui-source <public-gui-source> --check
```

## Import scope

The importer accepts the pinned writer's single-line 8×8 files with contiguous position keys from the first saved disc count onward and actual final disc counts or the writer's unset score. It rebuilds forced passes with the shared rules. Year-first dates such as `2000/01/02` are normalized to ISO dates. Other nonempty date text is preserved in the study notes. The importer rejects score overrides that disagree with the board. Compatibility evidence covers the pinned writer format. EX uses the saved board sequence and study metadata and recomputes analysis from its own settings.
