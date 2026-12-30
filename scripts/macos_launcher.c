/*
 * Universal Mach-O launcher for Etrade Portfolio.app.
 *
 * Runs Contents/Resources/launch_setup.sh to prepare the uv virtualenv and
 * resolve libpython, then loads libpython in-process via dlopen and invokes
 * Py_BytesMain so macOS Dock associates the window with Etrade Portfolio.app.
 */

#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

typedef int (*py_bytes_main_fn)(int, char **);

static void trim_newline(char *buf) {
    size_t len = strlen(buf);
    while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) {
        buf[--len] = '\0';
    }
}

static int parent_dir(char *path) {
    char *slash = strrchr(path, '/');
    if (!slash || slash == path) {
        return -1;
    }
    *slash = '\0';
    return 0;
}

static int run_setup_script(const char *script_path) {
    pid_t pid = 0;
    char *argv[] = {"/bin/bash", (char *)script_path, NULL};
    int rc = posix_spawn(&pid, "/bin/bash", NULL, NULL, argv, environ);
    if (rc != 0) {
        fprintf(stderr, "posix_spawn failed for %s: %s\n", script_path, strerror(rc));
        return 1;
    }
    int status = 0;
    if (waitpid(pid, &status, 0) < 0) {
        perror("waitpid");
        return 1;
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        fprintf(stderr, "launch_setup.sh exited with status %d\n", WEXITSTATUS(status));
        return 1;
    }
    return 0;
}

int main(int argc, char **argv) {
    (void)argc;
    (void)argv;

    char exe_raw[PATH_MAX];
    uint32_t exe_size = sizeof(exe_raw);
    if (_NSGetExecutablePath(exe_raw, &exe_size) != 0) {
        fprintf(stderr, "Executable path exceeds PATH_MAX\n");
        return 1;
    }

    char bundle_dir[PATH_MAX];
    if (!realpath(exe_raw, bundle_dir)) {
        perror("realpath");
        return 1;
    }
    /* <bundle>/Contents/MacOS/Etrade Portfolio -> <bundle> */
    if (parent_dir(bundle_dir) != 0 || parent_dir(bundle_dir) != 0 || parent_dir(bundle_dir) != 0) {
        fprintf(stderr, "Unexpected bundle layout: %s\n", exe_raw);
        return 1;
    }

    const char *home = getenv("HOME");
    if (!home || !home[0]) {
        fprintf(stderr, "HOME is not set\n");
        return 1;
    }

    char data_dir[PATH_MAX];
    char venv_dir[PATH_MAX];
    char log_file[PATH_MAX];
    char runtime_file[PATH_MAX];
    char app_dir[PATH_MAX];
    char desktop_script[PATH_MAX];
    char setup_script[PATH_MAX];

    snprintf(data_dir, sizeof(data_dir), "%s/.etrade_info", home);
    snprintf(venv_dir, sizeof(venv_dir), "%s/.venv", data_dir);
    snprintf(log_file, sizeof(log_file), "%s/etrade_info.log", data_dir);
    snprintf(runtime_file, sizeof(runtime_file), "%s/.python_runtime", data_dir);
    snprintf(app_dir, sizeof(app_dir), "%s/Contents/Resources/app", bundle_dir);
    snprintf(desktop_script, sizeof(desktop_script), "%s/desktop_app.py", app_dir);
    snprintf(setup_script, sizeof(setup_script), "%s/Contents/Resources/launch_setup.sh", bundle_dir);

    mkdir(data_dir, 0755);

    const char *old_path = getenv("PATH");
    char new_path[PATH_MAX * 2];
    snprintf(
        new_path,
        sizeof(new_path),
        "%s/.local/bin:/opt/homebrew/bin:/usr/local/bin:%s",
        home,
        old_path ? old_path : "/usr/bin:/bin"
    );

    setenv("PATH", new_path, 1);
    setenv("ETRADE_DATA_DIR", data_dir, 1);
    setenv("UV_PROJECT_ENVIRONMENT", venv_dir, 1);
    setenv("ETRADE_APP_BUNDLE", bundle_dir, 1);

    if (chdir(app_dir) != 0) {
        perror("chdir");
        return 1;
    }

    if (run_setup_script(setup_script) != 0) {
        return 1;
    }

    if (freopen(log_file, "a", stdout) != NULL) {
        dup2(fileno(stdout), STDERR_FILENO);
    }

    FILE *fp = fopen(runtime_file, "r");
    if (!fp) {
        fprintf(stderr, "Missing python runtime metadata: %s\n", runtime_file);
        return 1;
    }

    char libpython[PATH_MAX] = {0};
    char venv_python[PATH_MAX] = {0};
    if (!fgets(libpython, sizeof(libpython), fp) || !fgets(venv_python, sizeof(venv_python), fp)) {
        fclose(fp);
        fprintf(stderr, "Invalid python runtime metadata: %s\n", runtime_file);
        return 1;
    }
    fclose(fp);

    trim_newline(libpython);
    trim_newline(venv_python);

    void *handle = dlopen(libpython, RTLD_NOW | RTLD_GLOBAL);
    if (!handle) {
        fprintf(stderr, "dlopen(%s) failed: %s\n", libpython, dlerror());
        return 1;
    }

    py_bytes_main_fn py_main = (py_bytes_main_fn)dlsym(handle, "Py_BytesMain");
    if (!py_main) {
        fprintf(stderr, "dlsym(Py_BytesMain) failed: %s\n", dlerror());
        return 1;
    }

    char *py_argv[] = {venv_python, desktop_script, NULL};
    return py_main(2, py_argv);
}
