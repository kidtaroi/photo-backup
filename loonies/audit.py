import numpy as np, pandas as pd

df = pd.read_csv("AMZN_daily.csv")
df["date"] = pd.to_datetime(df["date"])
df["EMA12"] = df["close"].ewm(span=12, adjust=False).mean()
df["EMA26"] = df["close"].ewm(span=26, adjust=False).mean()
df["MACD"] = df["EMA12"] - df["EMA26"]
df["Signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
df["hist"] = df["MACD"] - df["Signal"]
df["EMA200"] = df["close"].ewm(span=200, adjust=False).mean()

buy = np.zeros(len(df), bool)
for i in range(1, len(df)):
    if (df["hist"].iat[i-1] < 0 < df["hist"].iat[i]
        and df.MACD.iat[i] < 0 and df.Signal.iat[i] < 0
        and df.close.iat[i] > df.EMA200.iat[i]):
        buy[i] = True

SL, TP = 0.02, 0.03

def run(mode="close", fee=0.0):
    cash = 1000.0
    equity = []
    in_trade = False
    entry = stop = target = 0.0
    trades = []
    for i in range(len(df)):
        c, h, l, o = df.close.iat[i], df.high.iat[i], df.low.iat[i], df.open.iat[i]
        if not in_trade:
            if buy[i]:
                entry, stop, target = c, c*(1-SL), c*(1+TP)
                in_trade = True
                equity.append(cash)
                continue
        else:
            exit_px = None
            tag = None
            if mode == "close":
                if c >= target: exit_px, tag = target, "win"
                elif c <= stop: exit_px, tag = stop, "loss"
            else:  # intrabar, pessimistic: stop first if both touched
                if l <= stop: exit_px, tag = stop, "loss"
                elif h >= target: exit_px, tag = target, "win"
                if mode == "gap" and exit_px is not None:
                    if o <= stop: exit_px = o          # gap through stop, fill at open
                    elif o >= target: exit_px = o      # gap through target, fill at open
            if exit_px is not None:
                gross = exit_px / entry
                net = gross * (1 - fee) * (1 - fee)
                cash *= net
                trades.append((df.date.iat[i], tag, net - 1))
                in_trade = False
        equity.append(cash)
    return cash, trades, equity

for mode, fee, label in [
    ("close", 0.0, "his code, no costs"),
    ("close", 0.001, "close-only fills, 0.1% round-trip cost"),
    ("intrabar", 0.0, "intrabar stops/targets, no costs"),
    ("gap", 0.0, "intrabar + gap fills at open, no costs"),
    ("gap", 0.001, "intrabar + gap fills + 0.1% cost"),
]:
    cash, trades, _ = run(mode, fee)
    n = len(trades)
    wins = sum(1 for t in trades if t[1] == "win")
    print(f"{label:45s} final=${cash:8.2f}  trades={n:3d}  win%={100*wins/n:5.1f}  "
          f"cagr={100*((cash/1000)**(1/20.8)-1):5.2f}%")

bh = 1000 * df.close.iat[-1] / df.close.iat[0]
print(f"\nBuy & hold AMZN 1999-11-01 -> 2020-08-07: ${bh:,.0f} "
      f"(cagr {100*((bh/1000)**(1/20.8)-1):.1f}%)")
print(f"Breakeven win rate at 3% target / 2% stop: {2/5*100:.0f}%")
