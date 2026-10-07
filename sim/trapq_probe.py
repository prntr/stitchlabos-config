"""Run G-code through Klipper's API socket and record every toolhead move.

Runs inside the virtual-klipper-printer container with Klipper's own Python
(sim/test_macros_sim.py calls it through `docker exec`). It subscribes to
motion_report/dump_trapq, sends the script, and prints one JSON object:

    {"error": null or "message", "moves": [[time, duration, start_velocity,
     acceleration, [x, y, z], [dir_x, dir_y, dir_z]], ...]}

Usage: trapq_probe.py SCRIPT [--job] [--settle SECONDS]
  --job   after the script returns, keep recording until the job is no
          longer printing (complete, cancelled, error or paused)
"""

import json
import socket
import sys
import time

SOCKET_PATH = "/home/printer/printer_data/comms/klippy.sock"
ETX = b"\x03"


class Probe:
    def __init__(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(SOCKET_PATH)
        self.sock.settimeout(0.1)
        self.buf = b""
        self.moves = []
        self.replies = {}
        self.next_id = 1

    def send(self, method, params):
        msg_id = self.next_id
        self.next_id += 1
        self.sock.sendall(json.dumps(
            {"id": msg_id, "method": method, "params": params}).encode() + ETX)
        return msg_id

    def pump(self):
        try:
            data = self.sock.recv(65536)
        except TimeoutError:
            return
        if not data:
            raise SystemExit("klippy closed the API socket")
        self.buf += data
        while ETX in self.buf:
            raw, self.buf = self.buf.split(ETX, 1)
            msg = json.loads(raw)
            if msg.get("q") == "trapq":
                self.moves.extend(msg["params"]["data"])
            elif "id" in msg:
                self.replies[msg["id"]] = msg

    def call(self, method, params, timeout=600.0):
        msg_id = self.send(method, params)
        deadline = time.time() + timeout
        while msg_id not in self.replies:
            if time.time() > deadline:
                raise SystemExit(f"timeout waiting for {method}")
            self.pump()
        return self.replies.pop(msg_id)

    def settle(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.pump()


def main(argv):
    script = argv[1]
    job = "--job" in argv
    settle = float(argv[argv.index("--settle") + 1]) if "--settle" in argv else 1.5
    probe = Probe()
    probe.call("motion_report/dump_trapq",
               {"name": "toolhead", "response_template": {"q": "trapq"}})
    # Moves of this script start at or after the end of everything queued now.
    now = probe.call("objects/query", {"objects": {
        "toolhead": ["print_time", "estimated_print_time"]}})["result"]["status"]["toolhead"]
    start = max(now["print_time"], now["estimated_print_time"])
    reply = probe.call("gcode/script", {"script": script})
    error = reply.get("error", {}).get("message") if "error" in reply else None
    if job and error is None:
        time.sleep(0.5)
        while True:
            state = probe.call("objects/query", {"objects": {"print_stats": ["state"]}})
            if state["result"]["status"]["print_stats"]["state"] != "printing":
                break
            probe.settle(0.3)
    probe.call("gcode/script", {"script": "M400"})
    probe.settle(settle)
    moves = [m for m in probe.moves if m[0] >= start - 1e-6]
    print(json.dumps({"error": error, "moves": moves}))


if __name__ == "__main__":
    main(sys.argv)
