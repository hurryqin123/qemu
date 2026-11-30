#!/usr/bin/env python3
"""Attach the P6 Linux serial console; Ctrl-] detaches without stopping QEMU."""
import argparse
import select
import socket
import sys
import termios
import tty


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('socket')
    args = ap.parse_args()
    saved = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    with socket.socket(socket.AF_UNIX) as conn:
        conn.connect(args.socket)
        try:
            if saved:
                tty.setraw(sys.stdin)
            conn.sendall(b'\n')
            while True:
                ready, _, _ = select.select([conn, sys.stdin.buffer], [], [])
                if conn in ready:
                    data = conn.recv(8192)
                    if not data:
                        break
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                if sys.stdin.buffer in ready:
                    data = sys.stdin.buffer.read1(8192)
                    if not data or b'\x1d' in data:
                        break
                    conn.sendall(data)
        finally:
            if saved:
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)


if __name__ == '__main__':
    main()
