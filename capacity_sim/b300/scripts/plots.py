"""Speed per person and GPU memory against requests per node, for each request type."""
import csv, matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot as plt
from matplotlib import font_manager as fm
for f in ('scripts/Montserrat-Regular.ttf', 'scripts/Montserrat-Bold.ttf'): fm.fontManager.addfont(f)
plt.rcParams.update({'font.family': 'MontserratStatic', 'axes.spines.top': False, 'axes.spines.right': False})
rows = [r for r in csv.DictReader(open('results/sweep.csv')) if r['error'] == 'False']
S = {'qwen27b_tp1': ('Qwen3.5-27B, 1 GPU per copy, 8 copies', '#1E5246'), 'dsv4flash_tp4ep4': ('DeepSeek V4 Flash, 4 GPUs per copy, 2 copies', '#5FB3A0'), 'dsv4flash_tp2ep2': ('DeepSeek V4 Flash, 2 GPUs per copy, 4 copies', '#B8862B')}
cases = ['chat', 'long_requests', 'agents_92k', 'agents_128k']
for metric, ylab, fn in [('tok_s_user', 'tokens a second per person', 'speed_per_person.png'), ('mem_gb_per_gpu', 'GPU memory used per GPU (GB), of 288', 'memory_per_gpu.png')]:
    fig, axs = plt.subplots(1, 4, figsize=(18, 4.6), sharey=True)
    for ax, case in zip(axs, cases):
        for cfg, (lab, col) in S.items():
            pts = sorted((int(r['bs_per_copy']) * int(r['copies_per_node']), float(r[metric])) for r in rows if r['config'] == cfg and r['case'] == case)
            if pts: ax.plot(*zip(*pts), color=col, lw=2, label=lab)
        if metric == 'tok_s_user':
            for y in (50, 30): ax.axhline(y, color='#999', lw=0.8, ls=':')
        else: ax.axhline(288, color='#999', lw=0.8, ls=':')
        ax.set_title(case.replace('_', ' '), fontsize=13); ax.set_xlabel('requests at once per node')
    axs[0].set_ylabel(ylab); axs[0].legend(frameon=False, fontsize=9)
    plt.tight_layout(); plt.savefig('figures/' + fn, dpi=130)
