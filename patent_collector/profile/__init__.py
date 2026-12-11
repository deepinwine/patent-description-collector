"""Data profile of the local patent mirror: everything runs on the local Parquet files with DuckDB, nothing is sent to BigQuery.

``sizes`` reads the Parquet footers only. ``extract`` makes the single pass over the shards that counts as a full
scan: it copies the small fields (number, country, dates, kind, family, classification codes, applicants) together
with "has effective text" flags into ``profile.duckdb``. ``stats`` and ``report`` then work on that database only.
"""
