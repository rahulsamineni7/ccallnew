"""
View Recent Voice AI Conversation Logs & Transcripts
===================================================
Usage:
  python view_conversation_logs.py             # Displays recent conversation logs
  python view_conversation_logs.py --limit 20  # Displays last 20 conversations
  python view_conversation_logs.py --sid <SID> # Displays full detail for a specific Call SID
"""

import os
import sys
import argparse
from datetime import datetime
from dotenv import load_dotenv

sys.path.insert(0, os.path.abspath("."))
load_dotenv(".env", override=True)

from backend.supabase_client import supabase as sb


def view_conversations(limit=10, specific_sid=None):
    print("=" * 80)
    print("                 ZYPHRA VOICE AI CONVERSATION LOGS")
    print("=" * 80)

    try:
        q = sb.table("calls").select("*")
        if specific_sid:
            q = q.eq("call_sid", specific_sid)
        else:
            q = q.order("created_at", desc=True).limit(limit)

        res = q.execute()
        calls = res.data or []

        if not calls:
            print("\nNo conversation logs found.")
            return

        print(f"\nDisplaying {len(calls)} most recent conversation(s):\n")

        for idx, c in enumerate(calls, 1):
            sid = str(c.get("call_sid") or c.get("id") or "")
            phone = str(c.get("from_number") or c.get("to_number") or "Unknown")
            status = str(c.get("status") or "completed")
            dur = c.get("duration") or 0
            created = str(c.get("created_at") or "")
            transcript = (c.get("transcript") or "").strip()
            rec_url = str(c.get("recording_url") or "")

            print("+" + "-" * 78 + "+")
            print(f"| Conversation #{idx} | Call SID: {sid:<44} |")
            print(f"| Caller: {phone:<18} | Status: {status:<10} | Duration: {dur}s | {created[:19]:<18} |")
            if rec_url:
                print(f"| Recording: {rec_url[:64]:<64} |")
            print("+" + "-" * 78 + "+")

            if transcript:
                print("| TRANSCRIPT:")
                for line in transcript.splitlines():
                    l_clean = line.strip()
                    if not l_clean:
                        continue
                    safe_line = l_clean.encode('ascii', 'replace').decode('ascii')
                    if any(safe_line.startswith(x) for x in ("Caller:", "Patient:", "User:")):
                        print(f"|   [CALLER]   {safe_line}")
                    elif any(safe_line.startswith(x) for x in ("AI:", "Agent:", "Assistant:")):
                        print(f"|   [VOICE AI] {safe_line}")
                    elif any(safe_line.startswith(x) for x in ("Tool:", "TOOL:", "EHR:")):
                        print(f"|   [EHR]      {safe_line}")
                    else:
                        print(f"|   {safe_line}")
            else:
                print("| [No transcript recorded for this call]")

            print("+" + "-" * 78 + "+\n")

    except Exception as e:
        print(f"[ERROR] Failed to fetch conversation logs: {e}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="View conversation logs")
    parser.add_argument("--limit", type=int, default=5, help="Number of conversations to display")
    parser.add_argument("--sid", type=str, default=None, help="View specific Call SID")
    args = parser.parse_args()

    view_conversations(limit=args.limit, specific_sid=args.sid)
