# Generic EX core experiment

This C++20 library implements the EX board representation and bounded exact search. It uses the same code for standard boards, small or medium rectangles and arbitrary wall topology up to 64×64. Compile without architecture-specific flags. A runtime ISA dispatcher is unnecessary until an optimized variant is available.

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

Load the library with `NativeExCore(path)` from `reversi_ex.ai.ex_core`. The adapter exposes legal destinations, capture bits and exact actual-disc or WDL search. Exact search compares the two sides according to the position's victory condition and records passes in the principal variation. The result identifies the native backend. The adapter reports load, ABI and call errors to its caller.

The budget and optional node limit bound each exact request. The deadline starts before native board preparation. Positions with more than 24 empty playable cells are ineligible for the experimental solver. Legal and capture probes support the full size and density range independently of that guard. Interrupted searches have no published score or variation.

The opt-in EX v5 profile uses the core for eligible best-move endgames after a Python checkpoint. Midgame evaluation and full candidate analysis use Python. The Windows build stages the Generic DLL under `native/ex_core` and verifies exact play through the same supervised runtime in the source snapshot and frozen distribution.
