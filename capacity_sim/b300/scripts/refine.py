"""Second pass: fill in every batch size between the last passing and first failing size from the coarse sweep,
so the reported maximum is exact to one request per copy. Appends to results/sweep.csv."""
import csv, sys
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, 'scripts'); import sweep
rows = list(csv.DictReader(open('results/sweep.csv')))
done = {(r['config'], r['case'], int(r['bs_per_copy'])) for r in rows}
jobs = set()
for cfg in sweep.CONFIGS:
    for case in sweep.CASES:
        sub = sorted([r for r in rows if r['config'] == cfg and r['case'] == case], key=lambda r: int(r['bs_per_copy']))
        for tgt in (50, 30):
            ok = [int(r['bs_per_copy']) for r in sub if r['error'] == 'False' and float(r['tok_s_user']) >= tgt and float(r['ttft_ms']) <= 3000 and float(r['mem_gb_per_gpu']) <= 275]
            if not ok: continue
            lo = max(ok); hi = next((int(r['bs_per_copy']) for r in sub if int(r['bs_per_copy']) > lo), None)
            if hi: jobs |= {(cfg, case, b) for b in range(lo + 1, hi) if (cfg, case, b) not in done}
jobs = sorted(jobs); print(len(jobs), 'refine runs')
with ThreadPoolExecutor(8) as ex: new = list(ex.map(sweep.run, jobs))
with open('results/sweep.csv', 'a', newline='') as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writerows(new)
