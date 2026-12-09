import subprocess
import sys

import duckdb

store, cfg = sys.argv[1], sys.argv[2]
reload = "--reload" in sys.argv

sql = """
WITH cp AS (
  SELECT v.as_of, v.measure, SUM(v.value) AS cpty_sum
  FROM xva_value v
  JOIN data_status s ON s.as_of = v.as_of AND s.run_id = v.run_id AND s.source = 'xva_system'
  GROUP BY 1, 2)
SELECT d.as_of, d.measure, d.value, cp.cpty_sum, d.value - cp.cpty_sum
FROM xva_desk_total d
JOIN cp ON cp.as_of = d.as_of AND cp.measure = d.measure
WHERE ABS(d.value - cp.cpty_sum) > 1
ORDER BY d.as_of, d.measure
"""
con = duckdb.connect(store, read_only=True)
rows = con.execute(" ".join(sql.split())).fetchall()
con.close()

for as_of, measure, total, cpty_sum, gap in rows:
    print(f"{as_of}  {measure}: desk total {total:,.2f}  counterparties {cpty_sum:,.2f}  gap {gap:,.2f}")
days = sorted({str(r[0]) for r in rows})
print(f"{len(days)} day(s) to reload: {', '.join(days) or 'none'}")

if reload:
    for d in days:
        print(f"--- reloading {d}")
        subprocess.run([sys.executable, "-m", "xva_landing.load_desk_csv", "--config", cfg, "--store", store,
                        "--from", d, "--to", d, "--reload",
                        "--source", "all=saved", "--source", "values=sp", "--source", "ssa=sp",
                        "--source", "variants=off"], check=False)