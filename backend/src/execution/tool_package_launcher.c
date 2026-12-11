/* Trusted fixed CPython startup, not a package-selected executable.
 *
 * All native enforcement is established here, in C, before the interpreter
 * starts: platform check, inherited-descriptor close, resource limits, exact
 * descriptor check, no_new_privs and the seccomp filter. The bootstrap then
 * needs no extension module (no ctypes/resource/struct) and only reads proof.
 */
#if !defined(__linux__) || !defined(__x86_64__) || __SIZEOF_POINTER__ != 8
#error "json-python-bwrap-v1 targets only native Linux x86_64"
#endif
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <unistd.h>

#define KILL 0x80000000U
#define DENIED 0x00050001U
#define ALLOWED 0x7fff0000U

/* seccomp_data: nr at 0, arch at 4, args[2] at 32. Check ABI FIRST; x32 and
 * every other ABI kill. mmap/mprotect may never create executable memory.
 * prlimit may only read. Then only bounded private file/pipe I/O, allocation,
 * clocks and process exit: no socket/IPC/fork/clone/exec/mount/ptrace or
 * policy-changing syscall. Everything else fails with EPERM. */
static const struct sock_filter FILTER[] = {
    {0x20, 0, 0, 4}, {0x15, 1, 0, 0xc000003e}, {0x06, 0, 0, KILL},
    {0x20, 0, 0, 0}, {0x45, 0, 1, 0x40000000}, {0x06, 0, 0, KILL},
    /* mmap (9) */
    {0x15, 0, 5, 9}, {0x20, 0, 0, 32}, {0x45, 0, 1, 4},
    {0x06, 0, 0, DENIED}, {0x06, 0, 0, ALLOWED}, {0x20, 0, 0, 0},
    /* mprotect (10) */
    {0x15, 0, 5, 10}, {0x20, 0, 0, 32}, {0x45, 0, 1, 4},
    {0x06, 0, 0, DENIED}, {0x06, 0, 0, ALLOWED}, {0x20, 0, 0, 0},
    /* prlimit64 (302): new_limit must be NULL */
    {0x15, 0, 7, 302}, {0x20, 0, 0, 32}, {0x15, 0, 3, 0}, {0x20, 0, 0, 36},
    {0x15, 0, 1, 0}, {0x06, 0, 0, ALLOWED}, {0x06, 0, 0, DENIED}, {0x20, 0, 0, 0},
    /* allow-list */
    {0x15, 0, 1, 0}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 1}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 3}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 4}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 5}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 6}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 8}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 11}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 12}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 13}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 14}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 15}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 17}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 19}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 20}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 24}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 25}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 28}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 39}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 60}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 63}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 72}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 79}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 89}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 96}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 97}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 98}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 100}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 102}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 104}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 107}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 108}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 186}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 202}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 217}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 228}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 231}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 257}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 262}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 267}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 269}, {0x06, 0, 0, ALLOWED}, {0x15, 0, 1, 318}, {0x06, 0, 0, ALLOWED},
    {0x15, 0, 1, 332}, {0x06, 0, 0, ALLOWED},
    {0x06, 0, 0, DENIED},
};
_Static_assert(sizeof(FILTER) / sizeof(FILTER[0]) == 113, "reviewed filter length");

static int refuse(const char *reason) {
    fprintf(stderr, "RuntimeError: %s\n", reason);
    return 1;
}

static int set_limit(int resource, rlim_t value) {
    struct rlimit limit = {value, value};
    return setrlimit(resource, &limit) == 0;
}

/* Runs before Py_PreInitialize; nothing here allocates Python memory. */
static int enforce(void) {
    struct utsname host;
    if (uname(&host) != 0 || strcmp(host.machine, "x86_64") != 0 || sizeof(void *) != 8)
        return refuse("tool_package_unsupported_platform");
    /* Even a trusted launcher must not forward its internal descriptors,
     * including one numbered above the current descriptor limit. */
    if (close_range(3, ~0U, 0) != 0) {
        if (errno != ENOSYS)
            return refuse("tool_package_descriptor_close_unavailable");
        /* Kernels before 5.9: close up to the hard limit, as CPython does. */
        struct rlimit files;
        if (getrlimit(RLIMIT_NOFILE, &files) != 0)
            return refuse("tool_package_rlimit_unavailable");
        /* Linux caps the descriptor limit at fs.nr_open, which fits in 32 bits. */
        unsigned int end = files.rlim_max == RLIM_INFINITY ? 1048576U : (unsigned int)files.rlim_max;
        for (unsigned int descriptor = 3; descriptor < end; ++descriptor)
            close((int)descriptor);
    }
    if (!set_limit(RLIMIT_CPU, 2) || !set_limit(RLIMIT_AS, 128 * 1024 * 1024)
        || !set_limit(RLIMIT_FSIZE, 65536) || !set_limit(RLIMIT_NOFILE, 64)
        || !set_limit(RLIMIT_CORE, 0))
        return refuse("tool_package_rlimit_unavailable");
    struct stat meta;
    for (int descriptor = 0; descriptor < 64; ++descriptor)
        if ((fstat(descriptor, &meta) == 0) != (descriptor < 3))
            return refuse("tool_package_inherited_descriptor");
    struct sock_fprog program = {(unsigned short)(sizeof(FILTER) / sizeof(FILTER[0])),
                                 (struct sock_filter *)FILTER};
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
        || prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program, 0, 0) != 0)
        return refuse("tool_package_seccomp_unavailable");
    return 0;
}

/* Python's own file runner reads run_filename through fopen and then clears
 * inheritance with ioctl(FIOCLEX), which the filter denies. The fixed bootstrap
 * is read here instead, under the filter, with an atomic O_CLOEXEC open. */
#define BOOTSTRAP_MAX 65536
static char bootstrap_source[BOOTSTRAP_MAX + 1];

static int read_bootstrap(void) {
    int fd = open("/bootstrap.py", O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0)
        return 0;
    size_t size = 0;
    while (size <= BOOTSTRAP_MAX) {
        ssize_t count = read(fd, bootstrap_source + size, BOOTSTRAP_MAX + 1 - size);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0) {
            close(fd);
            return count == 0 && size > 0 && strlen(bootstrap_source) == size;
        }
        size += (size_t)count;
    }
    close(fd);
    return 0;
}

static int checked(PyStatus status) {
    if (PyStatus_Exception(status) && status.err_msg)
        fprintf(stderr, "isolated Python startup failed: %s\n", status.err_msg);
    return !PyStatus_Exception(status);
}

int main(int argc, char **argv) {
    if (argc != 1 && !(argc == 2 && strcmp(argv[1], "preflight") == 0))
        return 2;
    /* The filter is installed before any interpreter code runs: the dynamic
     * loader already mapped libpython, and isolated startup without extension
     * modules maps no executable memory and needs only allowed syscalls. */
    if (enforce() != 0)
        return 1;
    if (!read_bootstrap())
        return 5;
    uint32_t seed;
    ssize_t received = -1;
    /* No device, environment seed, sleep, short-read or unavailable fallback. */
    for (int attempt = 0; attempt < 3; ++attempt) {
        received = getrandom(&seed, sizeof(seed), GRND_NONBLOCK);
        if (received >= 0 || errno != EINTR)
            break;
    }
    if (received != sizeof(seed))
        return 3;
    PyPreConfig preconfig;
    PyPreConfig_InitIsolatedConfig(&preconfig);
    preconfig.utf8_mode = 1;
    if (!checked(Py_PreInitialize(&preconfig)))
        return 4;
    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    config.use_hash_seed = 1;
    config.hash_seed = seed;
    config.parse_argv = 0;
    config.site_import = 0;
    config.write_bytecode = 0;
    config.module_search_paths_set = 1;
    int valid = checked(PyConfig_SetString(&config, &config.program_name, L"/runtime/bin/isolated-python"))
        && checked(PyConfig_SetString(&config, &config.executable, L"/runtime/bin/isolated-python"))
        && checked(PyConfig_SetString(&config, &config.home, L"/runtime"))
        && checked(PyConfig_SetString(&config, &config.filesystem_encoding, L"utf-8"))
        && checked(PyConfig_SetString(&config, &config.filesystem_errors, L"surrogateescape"))
        && checked(PyConfig_SetString(&config, &config.stdio_encoding, L"utf-8"))
        && checked(PyConfig_SetString(&config, &config.stdio_errors, L"strict"))
        && checked(PyConfig_SetBytesString(&config, &config.run_command, bootstrap_source))
        && checked(PyWideStringList_Append(&config.module_search_paths, L"/runtime/lib/python3.12"))
        && checked(PyWideStringList_Append(&config.argv, L"/bootstrap.py"));
    if (valid && argc == 2)
        valid = checked(PyWideStringList_Append(&config.argv, L"preflight"));
    if (valid)
        valid = checked(Py_InitializeFromConfig(&config));
    PyConfig_Clear(&config);
    if (!valid)
        return 4;
    return Py_RunMain();
}
