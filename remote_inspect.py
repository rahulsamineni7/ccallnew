import glob, sqlite3, os

print("--- DB Files ---")
for f in glob.glob('/opt/zyphra/*.db') + glob.glob('/opt/zyphra/backend/*.db'):
    try:
        c = sqlite3.connect(f)
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        print(f, tables)
        for t in tables:
            rows = c.execute(f"SELECT * FROM {t} LIMIT 5").fetchall()
            print(f"  Table {t}: {len(rows)} rows")
    except Exception as e:
        print(f, e)

print("\n--- Grep 9849298992 in /opt/zyphra ---")
os.system("grep -rn '9849298992' /opt/zyphra/*.py /opt/zyphra/*.md 2>/dev/null | head -n 20")

print("\n--- Grep VOBIZ_VIRTUAL_NUMBER in /opt/zyphra ---")
os.system("grep -rn '8065481676' /opt/zyphra/*.py /opt/zyphra/.env 2>/dev/null | head -n 20")
