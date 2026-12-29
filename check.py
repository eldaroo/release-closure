"""The one gate: python check.py runs the linter, the tests and the offline demo."""
import subprocess
import sys

for step in (["ruff", "check", "."], ["pytest", "-q"], ["demo"]):
    print(f"\n$ python -m {' '.join(step)}", flush=True)
    if subprocess.run([sys.executable, "-m", *step]).returncode:
        sys.exit(f"\ncheck FAILED at {step[0]}")
print("\ncheck OK")
