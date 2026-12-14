import pandas as pd
import matplotlib.pyplot as plt

CSV_PATH = r"C:\Users\domi\Desktop\cdddd\OSA_DRIVER\widmo.csv"

# Wczytanie danych i zamiana nazw kolumn na małe litery (level_dBm -> level_dbm)
df = pd.read_csv(CSV_PATH, comment="#")
df.columns = [c.strip().lower() for c in df.columns]

# Odfiltrowanie szumu podłogowego Yokogawy (-210 dBm)
df_clean = df.copy()
df_clean.loc[df_clean["level_dbm"] <= -200, "level_dbm"] = float("nan")

# Wyznaczenie piku głównego
idx_peak = df_clean["level_dbm"].idxmax()
peak_wl = df_clean.loc[idx_peak, "wavelength_nm"]
peak_dbm = df_clean.loc[idx_peak, "level_dbm"]

# Rysowanie wykresu
plt.figure(figsize=(11, 5), dpi=120)
plt.plot(
    df_clean["wavelength_nm"],
    df_clean["level_dbm"],
    color="#7c3aed",
    linewidth=1.1,
    label="Widmo OSA",
)
plt.scatter([peak_wl], [peak_dbm], color="#ef4444", zorder=5, label=f"Pik: {peak_wl:.2f} nm ({peak_dbm:.2f} dBm)")

plt.title(f"Widmo optyczne OSA ({len(df)} punktów)")
plt.xlabel("Długość fali [nm]")
plt.ylabel("Poziom mocy [dBm]")
plt.xlim(df["wavelength_nm"].min(), df["wavelength_nm"].max())
plt.ylim(df_clean["level_dbm"].min() - 5, peak_dbm + 5)
plt.grid(True, linestyle="--", alpha=0.4)
plt.legend()
plt.tight_layout()

plt.savefig("wykres_osa.png", dpi=300)
plt.show()