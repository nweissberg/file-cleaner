/* Bundled command-line Python for File Cleaner's EXR worker. */
#include <dlfcn.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <mach-o/dyld.h>

int main(int argc, char **argv) {
    char executable[PATH_MAX];
    char tool[PATH_MAX];
    char home[PATH_MAX];
    char library[PATH_MAX];
    uint32_t size = sizeof(executable);
    if (_NSGetExecutablePath(executable, &size) || !realpath(executable, tool)) return 1;
    char *name = strrchr(tool, '/');
    if (!name) return 1;
    *name = 0;
    const char *relative = "../Frameworks/Python.framework/Versions/3.13";
    if (snprintf(executable, sizeof(executable), "%s/%s", tool, relative) >= sizeof(executable) ||
        !realpath(executable, home)) return 1;
    if (snprintf(library, sizeof(library), "%s/Python", home) >= sizeof(library)) return 1;
    void *python = dlopen(library, RTLD_NOW | RTLD_GLOBAL);
    int (*run)(int, char **) = python ? dlsym(python, "Py_BytesMain") : NULL;
    if (!run) {
        fprintf(stderr, "Could not load bundled Python.\n");
        return 1;
    }
    unsetenv("PYTHONPATH");
    unsetenv("PYTHONEXECUTABLE");
    unsetenv("__PYVENV_LAUNCHER__");
    wchar_t *(*decode)(const char *, size_t *) = dlsym(python, "Py_DecodeLocale");
    void (*set_home)(const wchar_t *) = dlsym(python, "Py_SetPythonHome");
    void (*free_home)(void *) = dlsym(python, "PyMem_RawFree");
    if (!decode || !set_home || !free_home) return 1;
    wchar_t *python_home = decode(home, NULL);
    if (!python_home) return 1;
    // The two preview scripts use -I, which intentionally ignores PYTHONHOME.
    set_home(python_home);
    int result = run(argc, argv);
    free_home(python_home);
    return result;
}
