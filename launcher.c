#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
#include <limits.h>
#include <mach-o/dyld.h>

extern char **environ;

int main(int argc, char **argv) {
    (void)argc;

    // Resolve the directory containing this executable.
    // macOS has no /proc/self/exe; _NSGetExecutablePath is the native API.
    char exe_dir[PATH_MAX] = {0};
    char exe_path[PATH_MAX] = {0};
    uint32_t exe_path_size = sizeof(exe_path);
    if (_NSGetExecutablePath(exe_path, &exe_path_size) == 0) {
        char resolved[PATH_MAX];
        if (realpath(exe_path, resolved)) {
            char *slash = strrchr(resolved, '/');
            if (slash) *slash = '\0';
            snprintf(exe_dir, sizeof(exe_dir), "%s", resolved);
        }
    }
    if (exe_dir[0] == '\0' && argv && argv[0]) {
        char resolved[PATH_MAX];
        if (realpath(argv[0], resolved)) {
            char *slash = strrchr(resolved, '/');
            if (slash) *slash = '\0';
            snprintf(exe_dir, sizeof(exe_dir), "%s", resolved);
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

    const char *host_env = getenv("HOST");
    const char *host_str = host_env ? host_env : "0.0.0.0";

    char *uvicorn_argv[] = {
        uvicorn_path,
        "app:app",
        "--host", (char *)host_str,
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
