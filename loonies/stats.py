import pandas as pd, numpy as np
exec(open('audit.py').read().split('for mode, fee, label')[0])
cash, trades, eq = run("close", 0.0)
eq = pd.Series(eq)
dd = (eq/eq.cummax()-1).min()
# holding period in days: recompute from his prints logic
import re
txt = open('his_out.txt').read() if False else ""
print(f"final ${cash:.2f}, trades {len(trades)}, max DD of realized equity {dd*100:.1f}%")
