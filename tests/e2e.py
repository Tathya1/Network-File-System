#!/usr/bin/env python3
"""End-to-end test: a naming server, three storage servers and real clients on this machine.

Each step runs the interactive client with its commands on stdin, exactly as a user would type them,
and checks what it prints and what ends up on the storage servers' disks.

    make test          (or: python3 tests/e2e.py --bin bin)
"""
import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

NM_PORT = 8090  # fixed in naming.c


def host_ip():
    # The servers advertise the first address of `hostname -I`, so the test uses the same one.
    out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=True).stdout.split()
    return out[0]


def wait_port(ip, port, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection((ip, port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"port {port} never opened")


class Cluster:
    def __init__(self, bindir, workdir):
        self.bindir = os.path.abspath(bindir)
        self.workdir = workdir
        self.ip = host_ip()
        self.procs = {}
        self.env = dict(os.environ, ASAN_OPTIONS="verify_asan_link_order=0:detect_leaks=0")

    def spawn(self, name, args, cwd=None):
        log = open(os.path.join(self.workdir, f"{name}.out"), "w")
        # stdbuf: the programs print progress with printf; line-buffer it so the logs are useful.
        self.procs[name] = subprocess.Popen(["stdbuf", "-oL", os.path.join(self.bindir, args[0]), *args[1:]],
                                            cwd=cwd or self.workdir, stdout=log, stderr=subprocess.STDOUT, env=self.env)

    def client(self, *lines, timeout=60):
        script = "\n".join([*lines, "EXIT", ""])
        p = subprocess.run(["stdbuf", "-oL", os.path.join(self.bindir, "client"), self.ip, str(NM_PORT)],
                           input=script, capture_output=True, text=True, cwd=self.workdir, timeout=timeout,
                           env=self.env)
        return p.stdout + p.stderr

    def alive(self, name):
        return self.procs[name].poll() is None

    def stop(self):
        for p in self.procs.values():
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.procs.values():
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default="bin")
    ap.add_argument("--keep", action="store_true", help="keep the work directory for inspection")
    a = ap.parse_args()

    work = tempfile.mkdtemp(prefix="nfs-e2e-")
    # Each storage server runs in its own directory ("machine"), so a replica can only serve a file it
    # was actually sent.
    def disk(i, *parts):
        return os.path.join(work, f"ss{i}", f"d{i}", *parts)

    for i, text in ((1, "hello from one"), (2, "hello from two"), (3, "hello from three")):
        os.makedirs(disk(i))
        with open(disk(i, f"f{i}.txt"), "w") as f:
            f.write(text + "\n")
    os.makedirs(disk(1, "sub"))  # files are created inside a registered directory
    with open(disk(1, "sub", "g.txt"), "w") as f:
        f.write("in a subdirectory\n")

    c = Cluster(a.bin, work)
    failures = []

    def check(name, cond, detail=""):
        print(("PASS " if cond else "FAIL ") + name, flush=True)
        if not cond:
            failures.append(name)
            if detail:
                print("  ---- output ----\n  " + detail.replace("\n", "\n  "))

    try:
        c.spawn("naming", ["naming"])
        wait_port(c.ip, NM_PORT)
        for i in (1, 2, 3):
            c.spawn(f"storage{i}", ["storage", c.ip, str(NM_PORT), str(9300 + i), f"d{i}"],
                    cwd=os.path.join(work, f"ss{i}"))
            wait_port(c.ip, 9300 + i)
            time.sleep(1)
        # The third server triggers replica placement, which the naming server does with pauses.
        deadline = time.time() + 60
        while time.time() < deadline:
            out = c.client("READ", "d1/f1.txt", timeout=60)
            if "hello from one" in out:
                break
            time.sleep(2)

        check("READ a file on the first storage server", "hello from one" in out, out)
        out = c.client("READ", "d3/f3.txt")
        check("READ a file on the third storage server", "hello from three" in out, out)

        out = c.client("WRITE", "d2/f2.txt", "yes", "rewritten by the test")
        time.sleep(1)
        with open(disk(2, "f2.txt")) as f:
            on_disk = f.read()
        check("WRITE reaches the storage server's disk", "rewritten by the test" in on_disk, out + "\n[disk] " + on_disk)
        out = c.client("READ", "d2/f2.txt")
        check("READ returns what was written", "rewritten by the test" in out, out)

        out = c.client("CREATE_F", "d1/sub", "made.txt")
        time.sleep(1)
        made = disk(1, "sub", "made.txt")
        check("CREATE_F creates the file", os.path.exists(made), out)
        out = c.client("LIST", "d1")
        check("LIST shows the new file", "made.txt" in out and "f1.txt" in out, out)

        out = c.client("DELETE", "d1/sub/made.txt")
        time.sleep(1)
        check("DELETE removes the file", not os.path.exists(made), out)

        out = c.client("READ", "d9/missing.txt")
        check("READ of a missing file is reported", "not found" in out.lower(), out)

        out = c.client("LIST", "d1")
        c.client("LIST", "d2")  # the client disconnects right after: the server must survive it
        check("naming server survives clients disconnecting mid-reply", c.alive("naming"), out)
        for i in (1, 2, 3):
            check(f"storage server {i} still running", c.alive(f"storage{i}"))

        # Failover: with storage server 1 gone, its file must still be readable from a replica.
        c.procs["storage1"].kill()
        c.procs["storage1"].wait()
        time.sleep(3)
        out = c.client("READ", "d1/f1.txt")
        check("READ fails over to a replica when the primary is down", "hello from one" in out, out)
    finally:
        c.stop()
        log = open(os.path.join(work, "naming.out")).read() if os.path.exists(os.path.join(work, "naming.out")) else ""
        sanitizer = [n for n in os.listdir(work) if n.endswith(".out")
                     and ("ERROR: AddressSanitizer" in open(os.path.join(work, n)).read()
                          or "runtime error:" in open(os.path.join(work, n)).read())]
        check("no sanitizer reports", not sanitizer, "reports in: " + ", ".join(sanitizer))
        if failures or a.keep:
            print(f"logs kept in {work}")
        else:
            shutil.rmtree(work)
    print(f"{'FAILED' if failures else 'OK'}: {len(failures)} failure(s)")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
