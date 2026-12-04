"""Builders: Python that combines several stored procedure results into one input file, where the desk's own
script does more than a merge (for example Daily CR01.py, which adds sensitivities across procedures, groups
by counterparty and derives the counterparty type). A dataset uses one with `build: xva_landing.builders.<module>:
<function>` in desk_csv.yaml. A builder can run only procedures listed in stored_procs.yaml, through ctx.run.
"""
