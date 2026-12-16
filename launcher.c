#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
#include <limits.h>

extern char **environ;

int main(int argc, char **argv) {
    (void)argc;
    (void)argv;

    // Resolve directory containing this executable via /proc equivalent on macOS: use argv[0] realpath when possible.
    // Fallback to current working directory.
    char exe_dir[PATH_MAX] = {0};
    if (realpath("/proc/self/exe", exe_dir) == NULL) {
        // macOS does not expose /proc; use argv[0]
        // If argv[0] is a relative path, realpath it.
        if (argv && argv[0]) {
            char resolved[PATH_MAX];
            if (realpath(argv[0], resolved)) {
                // Strip basename
                char *slash = strrchr(resolved, '/');
                if (slash) *slash = '\0';
                snprintf(exe_dir, sizeof(exe_dir), "%s", resolved);
            }
        }
    }
    if (exe_dir[0] == '\0') {
        if (getcwd(exe_dir, sizeof(exe_dir)) == NULL) {
            fprintf(stderr, "getcwd failed\n");
            return 1;
        }
    }
    if (chdir(exe_dir) != 0) {
        perror("chdir");
        return 1;
    }
    if (setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", 1) != 0) {
        perror("setenv");
        return 1;
    }
    char uvicorn_path[PATH_MAX];
    snprintf(uvicorn_path, sizeof(uvicorn_path), "%s/.venv/bin/uvicorn", exe_dir);

    char port_str[10];
    const char *port_env = getenv("PORT");
    snprintf(port_str, sizeof(port_str), "%s", port_env ? port_env : "8094");

    char *uvicorn_argv[] = {
        uvicorn_path,
        "app:app",
        "--host", "0.0.0.0",
        "--port", port_str,
        NULL
    };
    pid_t pid;
    int rc = posix_spawn(&pid, uvicorn_argv[0], NULL, NULL, uvicorn_argv, environ);
    if (rc != 0) {
        fprintf(stderr, "posix_spawn failed: %d\n", rc);
        return 1;
    }
    int status = 0;
    if (waitpid(pid, &status, 0) == -1) {
        perror("waitpid");
        return 1;
    }
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}
