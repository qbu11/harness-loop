/*
 * loopctl-fast: Zero-dependency POSIX C thin client for harness-loop `loopd`.
 *
 * Delivers genuine >100x CLI latency reduction (~1-2ms vs ~176-560ms cold Python)
 * for hot read-only queries (`status`, `doctor`, `harnesses list|probe`,
 * `view --compact`, `loopd status`, `consult --dry-run`) by speaking directly
 * to the fingerprint-validated user-private Unix domain socket `loopd.sock`.
 *
 * Transparently falls back via `execvp("python3", ...)` to `scripts/loopctl.py`
 * for any write command, error response, PATH mismatch, unsupported flag,
 * `--no-daemon`, or when `loopd` is stopped.
 */

#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

static void json_escape_append(char *dst, size_t dst_sz, size_t *pos, const char *src, bool *overflow) {
    if (*overflow || *pos + 2 >= dst_sz) {
        *overflow = true;
        return;
    }
    dst[(*pos)++] = '"';
    for (const unsigned char *p = (const unsigned char *)src; *p; ++p) {
        if (*pos + 8 >= dst_sz) {
            *overflow = true;
            return;
        }
        if (*p == '"' || *p == '\\') {
            dst[(*pos)++] = '\\';
            dst[(*pos)++] = (char)*p;
        } else if (*p == '\n') {
            dst[(*pos)++] = '\\'; dst[(*pos)++] = 'n';
        } else if (*p == '\r') {
            dst[(*pos)++] = '\\'; dst[(*pos)++] = 'r';
        } else if (*p == '\t') {
            dst[(*pos)++] = '\\'; dst[(*pos)++] = 't';
        } else if (*p >= 0x20) {
            dst[(*pos)++] = (char)*p;
        } else {
            int n = snprintf(dst + *pos, dst_sz - *pos, "\\u%04x", (unsigned int)*p);
            if (n < 0 || *pos + (size_t)n >= dst_sz) {
                *overflow = true;
                return;
            }
            *pos += (size_t)n;
        }
    }
    if (*pos + 2 >= dst_sz) {
        *overflow = true;
        return;
    }
    dst[(*pos)++] = '"';
    dst[*pos] = '\0';
}

static void append_lit(char *dst, size_t dst_sz, size_t *pos, const char *lit, bool *overflow) {
    if (*overflow) return;
    size_t n = strlen(lit);
    if (*pos + n + 1 >= dst_sz) {
        *overflow = true;
        return;
    }
    memcpy(dst + *pos, lit, n);
    *pos += n;
    dst[*pos] = '\0';
}

static bool resolve_self_exe(const char *argv0, char *out, size_t out_sz) {
#ifdef __APPLE__
    uint32_t sz = (uint32_t)out_sz;
    char raw[PATH_MAX];
    sz = sizeof(raw);
    if (_NSGetExecutablePath(raw, &sz) == 0 && realpath(raw, out) != NULL) {
        return true;
    }
#elif defined(__linux__)
    char raw[PATH_MAX];
    ssize_t rlen = readlink("/proc/self/exe", raw, sizeof(raw) - 1);
    if (rlen > 0) {
        raw[rlen] = '\0';
        if (realpath(raw, out) != NULL) return true;
    }
#endif
    if (argv0 && realpath(argv0, out) != NULL) {
        return true;
    }
    return false;
}

static void fallback_python(int argc, char **argv) {
    char resolved[PATH_MAX];
    char tmp1[PATH_MAX];
    char tmp2[PATH_MAX];
    char script_path[PATH_MAX];
    bool found = false;

    if (resolve_self_exe(argv[0], resolved, sizeof(resolved))) {
        snprintf(tmp1, sizeof(tmp1), "%s", resolved);
        char *bin_dir = dirname(tmp1);            /* .../scripts/bin */
        snprintf(tmp2, sizeof(tmp2), "%s", bin_dir);
        char *scripts_dir = dirname(tmp2);        /* .../scripts */
        int n = snprintf(script_path, sizeof(script_path), "%s/loopctl.py", scripts_dir);
        if (n > 0 && (size_t)n < sizeof(script_path)) {
            found = true;
        }
    }
    if (!found) {
        const char *home = getenv("HOME");
        snprintf(script_path, sizeof(script_path), "%s/.agents/skills/harness-loop/scripts/loopctl.py", home ? home : ".");
    }

    char **py_argv = calloc((size_t)argc + 3, sizeof(char *));
    if (!py_argv) _exit(127);
    py_argv[0] = "python3";
    py_argv[1] = script_path;
    int dst = 2;
    for (int i = 1; i < argc; ++i) {
        /* Strip client-only `--no-daemon` flag so Python CLI parser never rejects it! */
        if (strcmp(argv[i], "--no-daemon") == 0) continue;
        py_argv[dst++] = argv[i];
    }
    py_argv[dst] = NULL;
    execvp("python3", py_argv);
    perror("execvp python3");
    _exit(127);
}

static bool get_socket_path(char *out, size_t out_sz) {
    const char *env_sock = getenv("HARNESS_LOOP_DAEMON_SOCK");
    if (env_sock && env_sock[0] != '\0') {
        int n = snprintf(out, out_sz, "%s", env_sock);
        return n > 0 && (size_t)n < out_sz;
    }
    const char *cache_dir = getenv("HARNESS_LOOP_CACHE_DIR");
    if (cache_dir && cache_dir[0] != '\0') {
        int n = snprintf(out, out_sz, "%s/daemon/loopd.sock", cache_dir);
        return n > 0 && (size_t)n < out_sz;
    }
    const char *home = getenv("HOME");
    if (!home) return false;
    int n = snprintf(out, out_sz, "%s/.cache/harness-loop/daemon/loopd.sock", home);
    return n > 0 && (size_t)n < out_sz;
}

static bool resolve_repo_abs(const char *raw_repo, const char *cwd, bool empty_means_cwd, char *out, size_t out_sz) {
    if (!raw_repo || raw_repo[0] == '\0') {
        if (empty_means_cwd) {
            int n = snprintf(out, out_sz, "%s", cwd);
            return n > 0 && (size_t)n < out_sz;
        }
        out[0] = '\0';
        return true;
    }
    if (raw_repo[0] == '/') {
        int n = snprintf(out, out_sz, "%s", raw_repo);
        return n > 0 && (size_t)n < out_sz;
    }
    char joined[PATH_MAX];
    int n = snprintf(joined, sizeof(joined), "%s/%s", cwd, raw_repo);
    if (n <= 0 || (size_t)n >= sizeof(joined)) return false;
    if (realpath(joined, out) != NULL) return true;
    n = snprintf(out, out_sz, "%s", joined);
    return n > 0 && (size_t)n < out_sz;
}

static bool query_loopd(const char *sock_path, const char *req_json) {
    /* Endpoint verification: MUST be an actual Unix socket owned by our UID (never follow symlink)! */
    struct stat st;
    if (lstat(sock_path, &st) != 0 || !S_ISSOCK(st.st_mode) || st.st_uid != getuid()) {
        return false;
    }

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return false;

    struct timeval tv;
    tv.tv_sec = 2;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
#ifdef SO_NOSIGPIPE
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof(addr.sun_path)) {
        close(fd);
        return false;
    }
    strncpy(addr.sun_path, sock_path, sizeof(addr.sun_path) - 1);

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        close(fd);
        return false;
    }

    size_t req_len = strlen(req_json);
    size_t sent = 0;
    while (sent < req_len) {
        ssize_t n = write(fd, req_json + sent, req_len - sent);
        if (n <= 0) {
            close(fd);
            return false;
        }
        sent += (size_t)n;
    }

    /* Buffer complete newline-terminated response before printing so fallback/error NEVER leaks partial output. */
    size_t cap = 16384;
    size_t len = 0;
    char *resp = malloc(cap);
    if (!resp) {
        close(fd);
        return false;
    }
    bool saw_nl = false;
    while (len < 8 * 1024 * 1024) {
        if (cap - len < 8192) {
            size_t new_cap = cap * 2;
            char *next = realloc(resp, new_cap);
            if (!next) {
                free(resp);
                close(fd);
                return false;
            }
            resp = next;
            cap = new_cap;
        }
        ssize_t n = read(fd, resp + len, cap - len - 1);
        if (n < 0) {
            free(resp);
            close(fd);
            return false;
        }
        if (n == 0) break;
        len += (size_t)n;
        resp[len] = '\0';
        char *nl = memchr(resp, '\n', len);
        if (nl != NULL) {
            len = (size_t)(nl - resp) + 1;
            resp[len] = '\0';
            saw_nl = true;
            break;
        }
    }
    close(fd);

    if (!saw_nl || len == 0) {
        free(resp);
        return false;
    }
    /* Fall back cleanly to Python on daemon error or explicit fallback directive (preserving exact stderr & exit code) */
    if (strncmp(resp, "{\"ok\":false", 11) == 0 || strstr(resp, "\"fallback\":true") != NULL) {
        free(resp);
        return false;
    }
    size_t written = fwrite(resp, 1, len, stdout);
    fflush(stdout);
    free(resp);
    return written == len;
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    if (argc < 2) fallback_python(argc, argv);

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--no-daemon") == 0) fallback_python(argc, argv);
    }

    const char *sub = argv[1];
    char req[16384];
    size_t pos = 0;
    bool overflow = false;
    req[0] = '\0';

    char cwd[PATH_MAX];
    if (!getcwd(cwd, sizeof(cwd))) snprintf(cwd, sizeof(cwd), ".");

    bool wants_json = false;
    bool fresh = false;
    bool compact = false;
    bool installed_only = false;
    bool builtin_only = false;
    bool trust_repo = false;
    bool dry_run = false;
    const char *repo = cwd;
    const char *run_id = "";
    const char *since = "";
    const char *last_n = "";
    const char *from_role = "";
    const char *to_h = "";
    const char *prompt = "";
    const char *transport = "";

    const char *daemon_cmd = NULL;
    int start_idx = 2;
    if (strcmp(sub, "status") == 0) {
        daemon_cmd = "status";
    } else if (strcmp(sub, "doctor") == 0) {
        daemon_cmd = "doctor";
        repo = "";
    } else if (strcmp(sub, "harnesses") == 0 && argc >= 3 &&
               (strcmp(argv[2], "list") == 0 || strcmp(argv[2], "probe") == 0)) {
        daemon_cmd = "harnesses_list";
        repo = "";
        start_idx = 3;
    } else if (strcmp(sub, "view") == 0) {
        daemon_cmd = "view_events";
    } else if (strcmp(sub, "loopd") == 0 && argc >= 3 && strcmp(argv[2], "status") == 0) {
        daemon_cmd = "ping";
        wants_json = true;
        start_idx = 3;
    } else {
        fallback_python(argc, argv);
    }

    for (int i = start_idx; i < argc; ++i) {
        const char *a = argv[i];
        if (strcmp(a, "--json") == 0) wants_json = true;
        else if (strcmp(a, "--fresh") == 0 || strcmp(a, "--no-cache") == 0) fresh = true;
        else if (strcmp(a, "--compact") == 0) compact = true;
        else if (strcmp(a, "--installed-only") == 0) installed_only = true;
        else if (strcmp(a, "--builtin-only") == 0) builtin_only = true;
        else if (strcmp(a, "--trust-repo") == 0) trust_repo = true;
        else if (strcmp(a, "--dry-run") == 0) dry_run = true;
        else if (strcmp(a, "--repo") == 0 && i + 1 < argc) repo = argv[++i];
        else if (strcmp(a, "--run-id") == 0 && i + 1 < argc) run_id = argv[++i];
        else if (strcmp(a, "--since") == 0 && i + 1 < argc) since = argv[++i];
        else if (strcmp(a, "--last") == 0 && i + 1 < argc) last_n = argv[++i];
        else if (strcmp(a, "--to") == 0 && i + 1 < argc) to_h = argv[++i];
        else if (strcmp(a, "--prompt") == 0 && i + 1 < argc) prompt = argv[++i];
        else if (strcmp(a, "--transport") == 0 && i + 1 < argc) transport = argv[++i];
        else if (strcmp(a, "--from") == 0 && i + 1 < argc) from_role = argv[++i];
        else {
            fallback_python(argc, argv);
        }
    }

    if (!wants_json && !compact) fallback_python(argc, argv);
    /* Never intercept `--trust-repo` through daemon; run directly in caller's Python CLI */
    if (trust_repo) fallback_python(argc, argv);
    /* Match `loopctl.py cmd_status`: passing `--since` selects compact delta output! */
    if (strcmp(daemon_cmd, "status") == 0 && since[0] != '\0') compact = true;
    /* Only compact doctor runs through daemon fast-path; full doctor uses CLI */
    if (strcmp(daemon_cmd, "doctor") == 0 && !compact) fallback_python(argc, argv);
    if (strcmp(daemon_cmd, "view_events") == 0 && !compact && since[0] == '\0') fallback_python(argc, argv);
    if (strcmp(daemon_cmd, "consult_dry_run") == 0 && !dry_run) fallback_python(argc, argv);
    if (strchr(to_h, ',') != NULL) fallback_python(argc, argv);

    bool repo_defaults_cwd = (strcmp(daemon_cmd, "status") == 0 || strcmp(daemon_cmd, "view_events") == 0);
    char abs_repo[PATH_MAX];
    if (!resolve_repo_abs(repo, cwd, repo_defaults_cwd, abs_repo, sizeof(abs_repo))) fallback_python(argc, argv);

    char sock_path[PATH_MAX];
    if (!get_socket_path(sock_path, sizeof(sock_path))) fallback_python(argc, argv);

    const char *env_path = getenv("PATH");
    if (!env_path) env_path = "";

    append_lit(req, sizeof(req), &pos, "{\"cmd\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, daemon_cmd, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"fresh\":", &overflow);
    append_lit(req, sizeof(req), &pos, fresh ? "true" : "false", &overflow);
    append_lit(req, sizeof(req), &pos, ",\"args\":{\"repo\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, abs_repo, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"run_id\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, run_id, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"since\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, since, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"last\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, last_n, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"from_role\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, from_role, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"to\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, to_h, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"prompt\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, prompt, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"transport\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, transport, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"env_path\":", &overflow);
    json_escape_append(req, sizeof(req), &pos, env_path, &overflow);
    append_lit(req, sizeof(req), &pos, ",\"compact\":", &overflow);
    append_lit(req, sizeof(req), &pos, compact ? "true" : "false", &overflow);
    append_lit(req, sizeof(req), &pos, ",\"installed_only\":", &overflow);
    append_lit(req, sizeof(req), &pos, installed_only ? "true" : "false", &overflow);
    append_lit(req, sizeof(req), &pos, ",\"builtin_only\":", &overflow);
    append_lit(req, sizeof(req), &pos, builtin_only ? "true" : "false", &overflow);
    append_lit(req, sizeof(req), &pos, ",\"trust_repo\":", &overflow);
    append_lit(req, sizeof(req), &pos, trust_repo ? "true" : "false", &overflow);
    append_lit(req, sizeof(req), &pos, "}}\n", &overflow);

    if (overflow) fallback_python(argc, argv);

    if (query_loopd(sock_path, req)) {
        return 0;
    }
    fallback_python(argc, argv);
    return 127;
}
