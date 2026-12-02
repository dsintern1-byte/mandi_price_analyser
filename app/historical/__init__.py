"""MandiLens historical data collection (CSV only).

Self-contained: it never touches the SQL database, the live-refresh pipeline or the dashboard.
Everything it stores is a row a government API actually returned; nothing is generated,
interpolated or filled in.
"""
