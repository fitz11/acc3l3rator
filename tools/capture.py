#!/usr/bin/env python3
"""Download a recorded run from the logger and save it as CSV.

    pip install pyserial            # matplotlib too, for --plot
    python3 tools/capture.py /dev/ttyACM0            # newest run
    python3 tools/capture.py /dev/ttyACM0 3 --plot   # run 3, then plot it

Close `espflash monitor` first: only one program can hold the port.
"""

import argparse
import sys
import time

import serial


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("port", help="serial port, e.g. /dev/ttyACM0")
    p.add_argument("run", nargs="?", type=int, help="run id (default: newest)")
    p.add_argument("-o", "--output", help="CSV file to write (default: run_<id>.csv)")
    p.add_argument("--plot", action="store_true", help="plot forward acceleration")
    args = p.parse_args()

    port = serial.Serial()
    port.port = args.port
    port.baudrate = 115200
    port.timeout = 5
    # Keep DTR/RTS low so opening the port does not reset the board.
    port.dtr = False
    port.rts = False
    port.open()

    with port:
        time.sleep(0.3)
        port.reset_input_buffer()
        cmd = "dump" if args.run is None else f"dump {args.run}"
        port.write(f"{cmd}\r".encode())

        rows: list[str] = []
        run_id = None
        end_line = ""
        while True:
            raw = port.readline()
            if not raw:
                sys.exit("Timed out waiting for the logger.")
            line = raw.decode(errors="replace").strip()
            if run_id is None:
                if line.startswith("=== BEGIN RUN"):
                    run_id = line.split()[-1]
                elif line.startswith("ERROR"):
                    sys.exit(line)
                continue
            if line.startswith("=== END RUN"):
                end_line = line
                break
            rows.append(line)

    out = args.output or f"run_{run_id}.csv"
    with open(out, "w") as f:
        f.write("\n".join(rows) + "\n")
    data_rows = sum(1 for r in rows if r and not r.startswith(("#", "t_s")))
    print(f"Saved run {run_id} ({data_rows} samples) to {out}")
    if "checksum=ok" not in end_line:
        print(f"WARNING: {end_line}", file=sys.stderr)

    if args.plot:
        plot(out, run_id)


def plot(path: str, run_id: str) -> None:
    import csv

    import matplotlib.pyplot as plt

    with open(path) as f:
        rows = list(csv.DictReader(line for line in f if not line.startswith("#")))
    t = [float(r["t_s"]) for r in rows]
    fwd = [float(r["fwd_g"]) for r in rows]
    plt.plot(t, fwd, linewidth=0.8)
    plt.axvline(0, color="grey", linestyle="--", linewidth=0.8)
    plt.xlabel("time from launch (s)")
    plt.ylabel("forward acceleration (g)")
    plt.title(f"Run {run_id}")
    plt.grid(alpha=0.3)
    plt.show()


if __name__ == "__main__":
    main()
