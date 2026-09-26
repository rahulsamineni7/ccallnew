"""
Live Log & Real-Time Call Monitor for Zyphra Voice AI
=====================================================
Usage:
  python stream_live_logs.py             # Streams live call logs, EHR actions & transcripts from Supabase
  python stream_live_logs.py --ec2       # Streams raw systemd logs live from the production EC2 server
"""

import os
import sys
import time
import json
import argparse
import subprocess
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv(".env", override=True)

EC2_HOST = "ubuntu@3.89.97.245"
SERVICE_NAME = "zyphra.service"


def stream_ec2_journal_logs():
    """Stream live logs directly from the production EC2 server journalctl."""
    key_path = "zyphra-deploy-key.pem"
    if not os.path.exists(key_path):
        key_path = os.path.expanduser("~/OneDrive/Desktop/localcodegenbackup/zyphra-deploy-key.pem")

    print("=" * 80)
    print(f"  CONNECTING TO LIVE EC2 LOG STREAM ({EC2_HOST})")
    print(f"  Using key: {key_path}")
    print(f"  Service:   {SERVICE_NAME}")
    print("  Press Ctrl+C to exit")
    print("=" * 80)

    cmd = f'ssh -o StrictHostKeyChecking=no -i "{key_path}" {EC2_HOST} "journalctl -u {SERVICE_NAME} -f -n 50 --no-pager"'
    try:
        process = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace"
        )
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
    except KeyboardInterrupt:
        print("\n[INFO] Stopped live log stream.")
    except Exception as e:
        print(f"\n[ERROR] Failed to connect to EC2: {e}")


def stream_supabase_call_logs():
    """Stream live calls, real-time transcripts, STT, LLM, and EHR tool executions."""
    from backend.supabase_client import supabase as sb

    print("=" * 80)
    print("      ZYPHRA REAL-TIME CALL & EHR ACTION MONITOR")
    print("      Listening for incoming/outgoing calls, transcripts & tool calls...")
    print("      Press Ctrl+C to exit")
    print("=" * 80)

    seen_call_sids = set()
    seen_transcripts = {}

    # Seed with existing recent call sids
    try:
        recent = sb.table("calls").select("call_sid, transcript, status").order("created_at", desc=True).limit(5).execute()
        for r in (recent.data or []):
            sid = r.get("call_sid")
            if sid:
                seen_call_sids.add(sid)
                seen_transcripts[sid] = r.get("transcript") or ""
    except Exception as e:
        print(f"[WARN] Initial fetch: {e}")

    print("\n[READY] Watching live calls in real-time...\n")

    while True:
        try:
            # Poll calls table for new or updated calls
            res = sb.table("calls").select("*").order("created_at", desc=True).limit(10).execute()
            calls = res.data or []

            for call in reversed(calls):
                sid = call.get("call_sid") or call.get("id")
                status = call.get("status") or "in-progress"
                phone = call.get("from_number") or call.get("to_number") or "Unknown"
                current_transcript = (call.get("transcript") or "").strip()
                prev_transcript = seen_transcripts.get(sid, "")

                if sid not in seen_call_sids:
                    seen_call_sids.add(sid)
                    seen_transcripts[sid] = current_transcript
                    ts = datetime.now().strftime("%H:%M:%S")
                    print("\n" + "#" * 80)
                    print(f"[{ts}] [NEW CALL STARTED] SID: {sid} | Caller: {phone} | Status: {status}")
                    print("#" * 80)
                    if current_transcript:
                        print(f"  Transcript:\n{current_transcript}\n")

                elif current_transcript != prev_transcript:
                    # Print newly appended lines in transcript
                    new_lines = current_transcript[len(prev_transcript):].strip()
                    seen_transcripts[sid] = current_transcript
                    ts = datetime.now().strftime("%H:%M:%S")

                    if new_lines:
                        for line in new_lines.splitlines():
                            line_clean = line.strip()
                            if not line_clean:
                                continue
                            if "Caller:" in line_clean or "Patient:" in line_clean or "User:" in line_clean:
                                print(f"[{ts}] \033[92m[CALLER]\033[0m {line_clean}")
                            elif "AI:" in line_clean or "Agent:" in line_clean or "Assistant:" in line_clean:
                                print(f"[{ts}] \033[94m[VOICE AI]\033[0m {line_clean}")
                            elif "Tool:" in line_clean or "TOOL" in line_clean or "EHR" in line_clean:
                                print(f"[{ts}] \033[93m[EHR ACTION]\033[0m {line_clean}")
                            else:
                                print(f"[{ts}] {line_clean}")

                if status in ("completed", "failed", "busy", "no-answer") and call.get("duration"):
                    if not call.get("_printed_completion"):
                        call["_printed_completion"] = True
                        ts = datetime.now().strftime("%H:%M:%S")
                        dur = call.get("duration", 0)
                        print(f"\n[{ts}] [CALL ENDED] SID: {sid} | Duration: {dur}s | Final Status: {status}\n" + "-" * 80)

            time.sleep(1.5)
        except KeyboardInterrupt:
            print("\n[INFO] Monitor stopped by user.")
            break
        except Exception as err:
            time.sleep(2.0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Zyphra Live Log Monitor")
    parser.add_argument("--ec2", action="store_true", help="Stream raw systemd logs directly from EC2")
    args = parser.parse_args()

    if args.ec2:
        stream_ec2_journal_logs()
    else:
        stream_supabase_call_logs()
