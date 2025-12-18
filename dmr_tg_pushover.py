#!/usr/bin/env python3
import argparse
import configparser
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"

# --- Regexes (Pi-Star MMDVM log style) ---

# TG voice headers
NETWORK_TG_HEADER_RE = re.compile(
    r"^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+received\s+network\s+voice\s+header\s+from\s+(?P<src>\S+)\s+to\s+TG\s+(?P<tg>\S+)",
    re.IGNORECASE,
)
RF_TG_HEADER_RE = re.compile(
    r"^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+received\s+RF\s+voice\s+header\s+from\s+(?P<src>\S+)\s+to\s+TG\s+(?P<tg>\S+)",
    re.IGNORECASE,
)

# Private voice headers (no "TG" keyword)
NETWORK_PRIVATE_HEADER_RE = re.compile(
    r"^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+received\s+network\s+voice\s+header\s+from\s+(?P<src>\S+)\s+to\s+(?P<dst>\S+)\s*$",
    re.IGNORECASE,
)
RF_PRIVATE_HEADER_RE = re.compile(
    r"^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+received\s+RF\s+voice\s+header\s+from\s+(?P<src>\S+)\s+to\s+(?P<dst>\S+)\s*$",
    re.IGNORECASE,
)

# Call Alert CSBK (page/ping)
NETWORK_CALL_ALERT_RE = re.compile(
    r"^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+received\s+network\s+Call\s+Alert\s+CSBK\s+from\s+(?P<src>\S+)\s+to\s+(?P<dst>\S+)\s*$",
    re.IGNORECASE,
)
RF_CALL_ALERT_RE = re.compile(
    r"^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+received\s+RF\s+Call\s+Alert\s+CSBK\s+from\s+(?P<src>\S+)\s+to\s+(?P<dst>\S+)\s*$",
    re.IGNORECASE,
)

# Talker Alias line
ALIAS_RE = re.compile(
    r'^M:\s+(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+DMR\s+Slot\s+(?P<slot>\d+),\s+Talker\s+Alias\s+"(?P<alias>.*)"\s*$',
    re.IGNORECASE,
)


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def pushover_send(token: str, user: str, title: str, message: str, priority: int = 0) -> int:
    data = urllib.parse.urlencode({
        "token": token,
        "user": user,
        "title": title,
        "message": message,
        "priority": str(priority),
    }).encode("utf-8")
    req = urllib.request.Request(PUSHOVER_URL, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()
        return resp.status


def follow_file(path: str):
    """Tail -F: follow file across rotation/truncation."""
    last_inode = None
    f = None
    pos = 0

    while True:
        try:
            st = os.stat(path)
            inode = st.st_ino
        except FileNotFoundError:
            time.sleep(0.5)
            continue

        if f is None or inode != last_inode:
            if f:
                try:
                    f.close()
                except Exception:
                    pass
            f = open(path, "r", encoding="utf-8", errors="replace")
            last_inode = inode
            f.seek(0, os.SEEK_END)  # start at end
            pos = f.tell()

        line = f.readline()
        if not line:
            # Detect truncation/rotation
            try:
                if os.stat(path).st_size < pos:
                    f.seek(0)
                    pos = 0
            except Exception:
                pass
            time.sleep(0.2)
            continue

        pos = f.tell()
        yield line.rstrip("\n")


def parse_csv_set(s: str):
    return {x.strip() for x in s.split(",") if x.strip()} if s else set()


def parse_csv_regexes(s: str):
    if not s:
        return []
    out = []
    for p in s.split(","):
        p = p.strip()
        if p:
            out.append(re.compile(p))
    return out


def matches_value(value: str, allow_set, allow_regexes) -> bool:
    if not allow_set and not allow_regexes:
        return True
    if value in allow_set:
        return True
    for r in allow_regexes:
        if r.search(value):
            return True
    return False


def cfg_get(cfg: configparser.ConfigParser, section: str, key: str, default=None):
    try:
        return cfg.get(section, key)
    except Exception:
        return default


def cfg_get_bool(cfg: configparser.ConfigParser, section: str, key: str, default: bool = False) -> bool:
    v = cfg_get(cfg, section, key, None)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def main():
    ap = argparse.ArgumentParser(
        description="Pi-Star MMDVM DMR alerts to Pushover (supports TG/private/call-alert; RF/network; config file)"
    )

    # Print help if run with no args at all
    if len(sys.argv) == 1:
        ap.print_help(sys.stderr)
        print("\nERROR: No arguments provided. Use --config or CLI options.\n", file=sys.stderr)
        sys.exit(1)

    ap.add_argument("--config", help="Path to INI config file (CLI overrides config values)")

    ap.add_argument("--log", help="Log file path (e.g. /var/log/pi-star/MMDVM-current.log)")
    ap.add_argument("--slot", type=int, help="Only this slot: 1 or 2. 0/omitted=any")
    ap.add_argument("--source", choices=["rf", "network", "both"], help="Alert on RF, network, or both")

    ap.add_argument("--mode", choices=["tg", "private", "alert", "both", "all"],
                    help="tg=talkgroup voice, private=private voice, alert=Call Alert CSBK, both=tg+private, all=tg+private+alert")

    ap.add_argument("--tg", help="Comma-separated TG names to allow (exact). Used for tg mode.")
    ap.add_argument("--from", dest="from_calls", help="Comma-separated allowed caller IDs/callsigns (exact)")
    ap.add_argument("--from-regex", help="Comma-separated regex patterns for allowed callers")
    ap.add_argument("--to", help="Comma-separated allowed destinations (exact). Use to alert only when someone calls you")

    ap.add_argument("--token", help="Pushover app token")
    ap.add_argument("--user", help="Pushover user/group key")
    ap.add_argument("--priority", type=int, help="Pushover priority (-2..2)")
    ap.add_argument("--cooldown", type=int, help="Seconds to suppress repeated alerts")
    ap.add_argument("--alias-ttl", type=float, help="Seconds an alias stays 'fresh' per slot")
    ap.add_argument("--debug", action="store_true", help="Enable debug logging")

    args = ap.parse_args()

    # ---- Load config (optional) ----
    cfg = configparser.ConfigParser()
    if args.config:
        if not os.path.exists(args.config):
            print(f"ERROR: Config file not found: {args.config}", file=sys.stderr)
            sys.exit(2)
        cfg.read(args.config)

    # ---- Resolve final options: CLI overrides config overrides defaults ----
    log = args.log or cfg_get(cfg, "main", "log")
    slot = args.slot if args.slot is not None else int(cfg_get(cfg, "main", "slot", 0))
    if slot not in (0, 1, 2):
        print("ERROR: --slot must be 0, 1, or 2", file=sys.stderr)
        sys.exit(2)

    source = (args.source or cfg_get(cfg, "main", "source", "both")).strip().lower()
    if source not in ("rf", "network", "both"):
        print("ERROR: source must be rf, network, or both", file=sys.stderr)
        sys.exit(2)

    mode = (args.mode or cfg_get(cfg, "main", "mode", "all")).strip().lower()
    if mode not in ("tg", "private", "alert", "both", "all"):
        print("ERROR: mode must be tg, private, alert, both, or all", file=sys.stderr)
        sys.exit(2)

    cooldown = args.cooldown if args.cooldown is not None else int(cfg_get(cfg, "main", "cooldown", 15))
    alias_ttl = args.alias_ttl if args.alias_ttl is not None else float(cfg_get(cfg, "main", "alias_ttl", 10.0))
    priority = args.priority if args.priority is not None else int(cfg_get(cfg, "main", "priority", 0))
    debug = args.debug or cfg_get_bool(cfg, "main", "debug", False)

    allowed_tg = parse_csv_set(args.tg or cfg_get(cfg, "tg", "allow", ""))
    allowed_from = parse_csv_set(args.from_calls or cfg_get(cfg, "filter", "from", ""))
    from_regexes = parse_csv_regexes(args.from_regex or cfg_get(cfg, "filter", "from_regex", ""))
    allowed_to = parse_csv_set(args.to or cfg_get(cfg, "filter", "to", ""))

    token = args.token or cfg_get(cfg, "pushover", "token")
    user = args.user or cfg_get(cfg, "pushover", "user")

    if not log or not token or not user:
        ap.print_help(sys.stderr)
        print("\nERROR: Missing required values: log, token, and user must be set via config or CLI.\n", file=sys.stderr)
        sys.exit(2)

    def want_tg() -> bool:
        return mode in ("tg", "both", "all")

    def want_private() -> bool:
        return mode in ("private", "both", "all")

    def want_alert() -> bool:
        return mode in ("alert", "all")

    # last alias seen per slot -> (alias, epoch)
    last_alias = {}
    # cooldown key -> last epoch sent
    last_sent = {}

    print(f"[{utc_now_str()}] Watching {log} (mode={mode}, source={source}, slot={slot or 'any'})", flush=True)

    for line in follow_file(log):
        # Capture alias lines first
        ma = ALIAS_RE.match(line)
        if ma:
            s = int(ma.group("slot"))
            if slot in (1, 2) and s != slot:
                continue
            last_alias[s] = (ma.group("alias"), time.time())
            if debug:
                print(f"[{utc_now_str()}] ALIAS S{s}: {last_alias[s][0]}", flush=True)
            continue

        # --- Call Alert CSBK ---
        if want_alert():
            mca = None
            src_type = None

            if source in ("network", "both"):
                mca = NETWORK_CALL_ALERT_RE.match(line)
                if mca:
                    src_type = "network"
            if mca is None and source in ("rf", "both"):
                mca = RF_CALL_ALERT_RE.match(line)
                if mca:
                    src_type = "rf"

            if mca:
                s = int(mca.group("slot"))
                if slot in (1, 2) and s != slot:
                    continue

                src = mca.group("src")
                dst = mca.group("dst")
                ts = mca.group("ts")

                if not matches_value(src, allowed_from, from_regexes):
                    if debug:
                        print(f"[{utc_now_str()}] SKIP call alert caller {src}", flush=True)
                    continue
                if allowed_to and dst not in allowed_to:
                    if debug:
                        print(f"[{utc_now_str()}] SKIP call alert to {dst}", flush=True)
                    continue

                key = (src_type, "call_alert", s, src, dst)
                now = time.time()
                if (now - last_sent.get(key, 0)) < cooldown:
                    continue

                title = f"DMR {src_type.upper()} S{s} CALL ALERT"
                msg = f"[{src_type.upper()}] Call Alert: {src} → {dst}\nLog: {ts}\nSeen: {utc_now_str()}"

                try:
                    pushover_send(token, user, title, msg, priority)
                    last_sent[key] = now
                    if debug:
                        print(f"[{utc_now_str()}] ALERT SENT {key}", flush=True)
                except Exception as e:
                    print(f"[{utc_now_str()}] PUSHOVER ERROR: {e}", file=sys.stderr, flush=True)

                continue  # handled this line

        # --- Voice headers (TG or Private) ---
        mh = None
        src_type = None
        kind = None  # "tg" or "private"

        # TG headers
        if want_tg():
            if source in ("network", "both"):
                mh = NETWORK_TG_HEADER_RE.match(line)
                if mh:
                    src_type, kind = "network", "tg"
            if mh is None and source in ("rf", "both"):
                mh = RF_TG_HEADER_RE.match(line)
                if mh:
                    src_type, kind = "rf", "tg"

        # Private headers
        if mh is None and want_private():
            if source in ("network", "both"):
                mh = NETWORK_PRIVATE_HEADER_RE.match(line)
                if mh:
                    src_type, kind = "network", "private"
            if mh is None and source in ("rf", "both"):
                mh = RF_PRIVATE_HEADER_RE.match(line)
                if mh:
                    src_type, kind = "rf", "private"

        if mh is None:
            continue

        s = int(mh.group("slot"))
        if slot in (1, 2) and s != slot:
            continue

        src = mh.group("src")
        ts = mh.group("ts")

        if not matches_value(src, allowed_from, from_regexes):
            if debug:
                print(f"[{utc_now_str()}] SKIP caller {src}", flush=True)
            continue

        now = time.time()
        alias = None
        if s in last_alias:
            a, seen = last_alias[s]
            if (now - seen) <= alias_ttl:
                alias = a

        if kind == "tg":
            tg = mh.group("tg")
            if allowed_tg and tg not in allowed_tg:
                continue

            key = (src_type, "tg", s, src, tg)
            if (now - last_sent.get(key, 0)) < cooldown:
                continue

            title = f"DMR {src_type.upper()} S{s} TG {tg}"
            head = f"[{src_type.upper()}] {src} → TG {tg}"
            msg = f"{head}\nLog: {ts}\nSeen: {utc_now_str()}"
            if alias:
                msg = f"{head}\nAlias: {alias}\nLog: {ts}\nSeen: {utc_now_str()}"

        else:
            dst = mh.group("dst")
            if allowed_to and dst not in allowed_to:
                if debug:
                    print(f"[{utc_now_str()}] SKIP private to {dst}", flush=True)
                continue

            key = (src_type, "private", s, src, dst)
            if (now - last_sent.get(key, 0)) < cooldown:
                continue

            title = f"DMR {src_type.upper()} S{s} PRIVATE"
            head = f"[{src_type.upper()}] Private call: {src} → {dst}"
            msg = f"{head}\nLog: {ts}\nSeen: {utc_now_str()}"
            if alias:
                msg = f"{head}\nAlias: {alias}\nLog: {ts}\nSeen: {utc_now_str()}"

        try:
            pushover_send(token, user, title, msg, priority)
            last_sent[key] = now
            if debug:
                print(f"[{utc_now_str()}] ALERT SENT {key}", flush=True)
        except Exception as e:
            print(f"[{utc_now_str()}] PUSHOVER ERROR: {e}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()

