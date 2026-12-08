"""Batch-size sweep with NVIDIA AIConfigurator 0.12.0 (cli estimate) on a DGX B300 node.
Every CLI call is saved verbatim under raw/, and parsed fields go to results/sweep.csv."""
import subprocess, re, csv, json, os, sys, itertools
from concurrent.futures import ThreadPoolExecutor
AIC = os.environ.get('AIC', '/home/claude/sim/venv/bin/aiconfigurator')
SP = os.environ.get('AIC_SYSTEMS', 'default,/home/claude/sim/repo/src/aiconfigurator/systems')
COMMON = ['--system', 'b300_sxm', '--backend', 'vllm', '--backend-version', '0.24.0', '--estimate-mode', 'agg', '--systems-paths', SP]
CONFIGS = {
  # name: (model path, tp, extra flags, copies per 8-GPU node)
  'qwen27b_tp1': ('Qwen/Qwen3.5-27B', 1, ['--gemm-quant-mode', 'fp8', '--kvcache-quant-mode', 'fp8'], 8),
  'dsv4flash_tp4ep4': ('deepseek-ai/DeepSeek-V4-Flash', 4, ['--etp', '1', '--ep', '4', '--gemm-quant-mode', 'fp8_block', '--moe-quant-mode', 'fp8_block', '--kvcache-quant-mode', 'fp8'], 2),
  'dsv4flash_tp2ep2': ('deepseek-ai/DeepSeek-V4-Flash', 2, ['--etp', '1', '--ep', '2', '--gemm-quant-mode', 'fp8_block', '--moe-quant-mode', 'fp8_block', '--kvcache-quant-mode', 'fp8'], 4),
}
CASES = {
  # name: (input tokens, output tokens, cached prefix tokens)
  'chat': (1000, 500, 0),
  'long_requests': (8000, 2000, 0),
  'agents_92k': (92000, 1200, 82800),
  'agents_128k': (128000, 1200, 115200),
}
BS = [1, 2, 4, 8, 12, 16, 20, 24, 28, 32, 40, 48, 56, 64, 72, 80, 88, 96, 104, 112, 120, 128, 136, 144, 152, 160, 176, 192, 224, 256]
FIELDS = {'ttft_ms': r'TTFT:\s+([\d.]+)', 'tpot_ms': r'TPOT:\s+([\d.]+)', 'latency_ms': r'Request Latency:\s+([\d.]+)',
          'tok_s_user': r'tokens/s/user:\s+([\d.]+)', 'tok_s_gpu': r'tokens/s/gpu:\s+([\d.]+)', 'tok_s': r'tokens/s:\s+([\d.]+)',
          'mem_gb_per_gpu': r'Memory \(GPU\):\s+([\d.]+)'}
def run(job):
    cfg, case, bs = job
    model, tp, extra, copies = CONFIGS[cfg]; isl, osl, pf = CASES[case]
    cmd = [AIC, 'cli', 'estimate', '--model-path', model, '--isl', str(isl), '--osl', str(osl), '--prefix', str(pf), '--bs', str(bs), '--tp', str(tp)] + COMMON + extra
    p = subprocess.run(cmd, capture_output=True, text=True); out = p.stdout + p.stderr
    open(f'raw/{cfg}__{case}__bs{bs}.txt', 'w').write('$ ' + ' '.join(cmd) + '\n\n' + out)
    row = {'config': cfg, 'model': model, 'tp': tp, 'copies_per_node': copies, 'case': case, 'isl': isl, 'osl': osl, 'prefix': pf, 'bs_per_copy': bs}
    for k, rx in FIELDS.items():
        m = re.search(rx, out); row[k] = float(m.group(1)) if m else None
    row['error'] = p.returncode != 0 or row['tpot_ms'] is None
    row['low_fidelity_fallback'] = 'low-fidelity fallback' in out
    return row
if __name__ == '__main__':
    jobs = list(itertools.product(CONFIGS, CASES, BS))
    with ThreadPoolExecutor(int(os.environ.get('THREADS', 8))) as ex: rows = list(ex.map(run, jobs))
    with open('results/sweep.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
    print(len(rows), 'runs,', sum(r['error'] for r in rows), 'errors')
