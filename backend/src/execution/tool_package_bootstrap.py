"""Trusted fixed-profile bootstrap; no backend imports or package search paths.

Run by the trusted C launcher (``tool_package_launcher.c``) as isolated CPython
without site or bytecode writes, before the reviewed package code. The launcher
has already checked the platform, closed inherited descriptors, set the
resource limits, set no_new_privs and installed the seccomp filter before the
interpreter started. This file imports only built-in or pure-Python modules
(no extension module exists in the fixed closure) and verifies that
enforcement from the kernel's own view before any package work.
"""
import json
import os
import sys

LIMITS = (("Max cpu time", "2"), ("Max address space", str(128 * 1024 * 1024)),
          ("Max file size", "65536"), ("Max open files", "64"),
          ("Max core file size", "0"))


def main():
    if sys.platform != "linux" or os.uname().machine != "x86_64" or sys.maxsize != 2**63 - 1:
        raise RuntimeError("tool_package_unsupported_platform")
    initial_fds = []
    for descriptor in range(64):
        try:
            os.fstat(descriptor)
            initial_fds.append(descriptor)
        except OSError:
            pass
    if initial_fds != [0, 1, 2]:
        raise RuntimeError("tool_package_inherited_descriptor")
    with open("/proc/self/status", "r", encoding="utf-8") as source:
        status = {line.split(":", 1)[0]: line.split(":", 1)[1].strip()
                  for line in source if ":" in line}
    with open("/proc/self/limits", "r", encoding="utf-8") as source:
        limits = {label: line[len(label):].split()[:2]
                  for line in source for label, _ in LIMITS if line.startswith(label + " ")}
    proof = {"profile": "json-python-bwrap-v1", "arch": "linux-x86_64",
             "initial_fds": initial_fds, "seccomp": status.get("Seccomp"),
             "no_new_privs": status.get("NoNewPrivs"), "effective_caps": status.get("CapEff"),
             "cpu_seconds": 2, "address_space_bytes": 128 * 1024 * 1024,
             "file_size_bytes": 65536, "max_fds": 64, "no_learning": True}
    if (proof["seccomp"] != "2" or proof["no_new_privs"] != "1" or proof["effective_caps"] != "0000000000000000"
            or any(limits.get(label) != [value, value] for label, value in LIMITS)):
        raise RuntimeError("tool_package_enforcement_unavailable")
    print(json.dumps(proof, sort_keys=True), flush=True)
    if len(sys.argv) == 2 and sys.argv[1] == "preflight":
        return
    if len(sys.argv) != 1:
        raise RuntimeError("tool_package_arguments_invalid")
    with open("/package.py", "rb") as source:
        code = source.read(32769)
    if len(code) > 32768:
        raise RuntimeError("tool_package_code_limit")
    exec(compile(code, "/package.py", "exec"), {"__name__": "__main__"})


if __name__ == "__main__":
    main()
