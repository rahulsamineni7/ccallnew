import datetime

def check():
    b_s = "2026-07-08T14:00:00+05:30"
    b_e = "2026-07-08T16:00:00+05:30"
    
    b_sd = datetime.datetime.fromisoformat(b_s.replace("Z", "+00:00"))
    b_ed = datetime.datetime.fromisoformat(b_e.replace("Z", "+00:00"))
    
    slot_start = datetime.datetime.fromisoformat("2026-07-08T15:00:00+05:30")
    slot_end = datetime.datetime.fromisoformat("2026-07-08T15:30:00+05:30")
    
    conflict = False
    if slot_start < b_ed and slot_end > b_sd:
        conflict = True
        
    print(f"slot_start: {slot_start}")
    print(f"slot_end: {slot_end}")
    print(f"b_sd: {b_sd}")
    print(f"b_ed: {b_ed}")
    print(f"conflict: {conflict}")

if __name__ == "__main__":
    check()
