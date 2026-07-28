import os
import re

files_to_patch = [
    "agent_scheduled.py",
    "agent_groq.py",
    "aws_agent_groq.py",
    "aws_agent_scheduled.py"
]

for filename in files_to_patch:
    if not os.path.exists(filename):
        print(f"Skipping {filename}")
        continue
    with open(filename, "r", encoding="utf-8") as f:
        content = f.read()
    
    # We want to replace:
    # if not _already_booked and not _said_goodbye:
    # with:
    # _requires_booking = (not hasattr(self, '_tool_scope')) or (self._tool_scope is None) or ("book_appointment" in self._tool_scope)
    # if _requires_booking and not _already_booked and not _said_goodbye:
    
    # But we have to preserve indentation.
    
    def replacer(match):
        indent = match.group(1)
        replacement = f"{indent}_requires_booking = (not hasattr(self, '_tool_scope')) or (self._tool_scope is None) or ('book_appointment' in self._tool_scope)\n{indent}if _requires_booking and not _already_booked and not _said_goodbye:"
        return replacement

    pattern = r"^([ \t]+)if not _already_booked and not _said_goodbye:"
    new_content = re.sub(pattern, replacer, content, flags=re.MULTILINE)
    
    with open(filename, "w", encoding="utf-8") as f:
        f.write(new_content)
    
    print(f"Patched {filename}")
