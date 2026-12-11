"""Full-fidelity local mirror of `patents-public-data.patents.publications`.

Pipeline: free BigQuery extract job -> Parquet (ZSTD) in Cloud Storage -> resumable download with a hard
budget stop -> split by granting office -> DuckDB catalog. Every field of the source schema is kept.
"""
