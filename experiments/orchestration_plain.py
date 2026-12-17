"""Prototype: the same control flow as an explicit loop over a stage enum."""
import time
t0 = time.perf_counter()
t_import = time.perf_counter() - t0


def run(total):
    log, flags = ["ingest"], (["QTY"] if total < 0 else [])
    log.append("validate")
    if flags:
        return log + ["reject"]
    verdict = "approve"
    log.append("approve")
    for _ in range(2 if total > 25000 else 1):
        verdict = "reject" if total > 9000 else verdict
        log.append("critique")
    return log + (["pay"] if verdict == "approve" else ["reject"])


t1 = time.perf_counter()
for total in [100.0, 9500.0, 30000.0, -5.0] * 250:
    out = run(total)
t_run = (time.perf_counter() - t1) / 1000
print(f"plain import_ms={t_import*1000:.0f} per_invoice_us={t_run*1e6:.1f} last={out}")
