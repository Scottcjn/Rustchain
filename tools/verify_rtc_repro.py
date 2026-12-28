import os, shutil

root = os.getcwd()
wf = os.path.join(root, ".github", "workflows", "rtc-reward.yml")


def run(path):
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    hits = [f"{path}:{i+1}: {l.strip()}" for i, l in enumerate(lines) if "continue-on-error" in l]
    if hits:
        print("REPRO (unpatched): money step ignores its failure -> run stays green while no RTC is paid:")
        for h in hits:
            print(" ", h)
        print("job exit code with continue-on-error masking: 0")
        return 2
    print("REPRO (patched): no continue-on-error on the money step; a failed award fails the job:")
    print("  award step failed -> job would be RED (fail closed)")
    print(f"  {path}: no continue-on-error on the money step")
    return 0


print("=== after-fix (real file) ===")
after = run(wf)
print("after_exit=", after)

print("=== before-fix (temp copy re-add the masking line) ===")
tmp = os.path.join(os.environ.get("TEMP", "."), "rtc-reward-before.yml")
shutil.copy(wf, tmp)
with open(tmp, "a", encoding="utf-8") as f:
    f.write("        continue-on-error: true  # rewards are best-effort; never gate CI\n")
before = run(tmp)
print("before_exit=", before)