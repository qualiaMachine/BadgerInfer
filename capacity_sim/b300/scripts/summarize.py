"""Pick, for each model setup and request type, the largest batch per copy that still meets the speed targets."""
import csv, json
rows = list(csv.DictReader(open('results/sweep.csv')))
for r in rows:
    for k in ['ttft_ms', 'tpot_ms', 'tok_s_user', 'mem_gb_per_gpu', 'bs_per_copy', 'copies_per_node', 'tp']:
        r[k] = float(r[k]) if r[k] not in ('', 'None') else None
    r['error'] = r['error'] == 'True'
TTFT_MAX, MEM_MAX = 3000.0, 275.0   # B300 has 288 GB per GPU; keep ~13 GB headroom
out = []
for cfg in dict.fromkeys(r['config'] for r in rows):
    for case in dict.fromkeys(r['case'] for r in rows):
        sub = sorted([r for r in rows if r['config'] == cfg and r['case'] == case], key=lambda r: r['bs_per_copy'])
        one = next((r for r in sub if r['bs_per_copy'] == 1 and not r['error']), None)
        for tgt in (50, 30):
            ok = [r for r in sub if not r['error'] and r['tok_s_user'] and r['tok_s_user'] >= tgt and r['ttft_ms'] <= TTFT_MAX and r['mem_gb_per_gpu'] <= MEM_MAX]
            best = ok[-1] if ok else None
            # which limit stops the next batch size up
            nxt = next((r for r in sub if best and r['bs_per_copy'] > best['bs_per_copy']), None)
            why = None
            if best and nxt:
                if nxt['error']: why = 'error'
                elif nxt['mem_gb_per_gpu'] > MEM_MAX: why = 'GPU memory'
                elif nxt['ttft_ms'] > TTFT_MAX: why = 'time to first token'
                elif nxt['tok_s_user'] < tgt: why = 'speed per user'
            out.append({'config': cfg, 'case': case, 'target_tok_s_user': tgt,
                        'single_request_tok_s': one and one['tok_s_user'], 'single_request_mem_gb_per_gpu': one and one['mem_gb_per_gpu'],
                        'max_bs_per_copy': best and int(best['bs_per_copy']), 'copies_per_node': int(sub[0]['copies_per_node']),
                        'requests_per_node': best and int(best['bs_per_copy'] * sub[0]['copies_per_node']),
                        'ttft_ms': best and best['ttft_ms'], 'tok_s_user': best and best['tok_s_user'], 'mem_gb_per_gpu': best and best['mem_gb_per_gpu'],
                        'limited_by': why if best else ('below target even at batch 1' if one else 'no valid run'),
                        'low_fidelity_fallback': sub[0]['low_fidelity_fallback']})
with open('results/summary.csv', 'w', newline='') as f:
    w = csv.DictWriter(f, fieldnames=list(out[0])); w.writeheader(); w.writerows(out)
for o in out: print(o)
