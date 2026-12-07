"""Remove the duplicated old JS block from P2 index.html.

The new script (with auth) was inserted ending with </script>.
The old functions remain below it, ending with a second </script>.
Delete from the first line after the new </script> that starts the old
'async function loadProjects' block through the final '</script>'.
"""
import re

PATH = r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\Project2\frontend\index.html"
src = open(PATH, encoding="utf-8").read()

# Find all script-closing tags
closes = [m.end() for m in re.finditer(r"</script>", src)]
print(f"Found {len(closes)} </script> tags")

if len(closes) < 2:
    print("Expected at least 2 script tags — nothing to do")
    raise SystemExit(0)

# Old duplicate block: starts right after the FIRST </script>,
# ends at the LAST </script> (inclusive).
first_close = closes[0]
last_close = closes[-1]

# Verify the content between is the old duplicate code
between = src[first_close:last_close]
count_lp = between.count("async function loadProjects")
print(f"Duplicate block contains loadProjects: {count_lp} time(s)")
print(f"Block length: {len(between)} chars")

if "async function loadProjects" not in between:
    print("No duplicate found in between-block — aborting")
    raise SystemExit(0)

# Remove everything between first </script> and last </script> inclusive of last
new = src[:first_close] + "\n</script>\n"
# Keep whatever follows the last </script> (i.e. </body></html>)
tail = src[last_close:]
new += tail

open(PATH, "w", encoding="utf-8").write(new)
print("Dedup done.")

# Verify
c = open(PATH, encoding="utf-8").read()
print(f"After: script tags = {c.count('<script>')} / {c.count('</script>')}")
print(f"After: loadProjects = {c.count('async function loadProjects')}")
print(f"After: startProject = {c.count('async function startProject')}")
print(f"After: doLogin = {c.count('async function doLogin')}")
print(f"Total lines: {c.count(chr(10))}")
