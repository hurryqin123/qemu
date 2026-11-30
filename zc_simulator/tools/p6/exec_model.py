#!/usr/bin/env python3
"""Exec the model with a parent-death signal, retaining the supervised PID."""
import ctypes
import os
import signal
import sys

if __name__ == '__main__':
    expected_parent = int(sys.argv[1])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0):  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), 'PR_SET_PDEATHSIG')
    if os.getppid() != expected_parent:
        sys.exit(125)
    os.execv(sys.argv[2], sys.argv[2:])
