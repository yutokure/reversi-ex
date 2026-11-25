# EX native core

The C++20 core shares move generation, flips and pass handling across standard boards, rectangles and wall topologies up to 64×64. EX v6 uses its v3-equivalent evaluation, iterative deepening, PVS, transposition table and exact endgame search from the supervised worker. Very Hard and Master use v6 by default. Best-move and full-candidate requests have separate search paths through the same core.

On Linux:

```sh
g++ -std=c++20 -O3 -Wall -Wextra -Wpedantic -fPIC -shared -fvisibility=hidden \
    native/ex_core/ex_core.cpp -o /tmp/libreversi_ex_core.so
PYTHONPATH=src REVERSI_EX_NATIVE_CORE=/tmp/libreversi_ex_core.so python -m unittest tests.test_ex_native_core
```

From a Windows x64 Native Tools command prompt:

```bat
cl /std:c++20 /O2 /W4 /EHsc /LD native\ex_core\ex_core.cpp /Fe:reversi_ex_core.dll
set REVERSI_EX_NATIVE_CORE=%CD%\reversi_ex_core.dll
set PYTHONPATH=src
python -m unittest tests.test_ex_native_core
```

Load the library with `NativeExCore(path)` from `reversi_ex.ai.ex_core`. The adapter also exposes legal destinations, capture bits and the legacy exact actual-disc or WDL search. Exact search uses the position's victory condition and records passes in the principal variation. The product controller uses a single native deadline for iterative deepening, WDL proof and actual-disc proof. A best-move WDL search may stop on a proven win. All-candidate requests must prove every legal move individually. Earlier DLLs without the controller use Python for explicit WDL. Results identify their backend and whether a value is estimated or proven.

The adapter passes the remaining deadline to the timed native search and checks completed snapshots against the Python rules before publication. Cancellation keeps the last verified iteration when possible. Library errors and unsupported requests use the Python fallback. After a fatal native exit the next request can use Python. After a 15-second cooldown a later request may try native once. Two consecutive failures quarantine the installation. Replacing the library, explicitly retrying native in study, or restarting the app permits another attempt. The ready worker measures its response budget from submission and reserves time for the reply. Cold startup has a separate three-second preparation limit.

The opt-in EX v5 profile continues to use the legacy exact solver for eligible best-move endgames after a Python checkpoint. Its exact solver entry point accepts up to 24 empty playable cells. The v6 midgame entry point supports wider positions.

The Windows distribution always includes a baseline x64 DLL. The dual distribution also includes an AVX2 DLL, selected only after the OS reports AVX2 support. Set `REVERSI_EX_FORCE_GENERIC=1` to exercise the Generic DLL. The package receipt records both variants and their source hashes. See the [Windows distribution guide](../../docs/WINDOWS_DISTRIBUTION.md).
