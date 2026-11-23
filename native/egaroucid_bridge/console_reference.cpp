// SPDX-License-Identifier: GPL-3.0-or-later
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <cstring>

// The pinned Console converts its module path through narrow C++ strings.
// Resolve its resources from the test working directory on Windows instead.
static DWORD console_module_path(HMODULE, LPSTR output, DWORD capacity) {
    constexpr char path[] = "./egaroucid-console-generic.exe";
    if (capacity < sizeof(path)) {
        return 0;
    }
    std::memcpy(output, path, sizeof(path));
    return sizeof(path) - 1;
}

#undef GetModuleFileName
#define GetModuleFileName console_module_path
#include "Egaroucid_for_Console.cpp"
