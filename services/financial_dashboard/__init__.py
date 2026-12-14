"""Financial Relationship Dashboard (Excel mode only).

Read-only consumer of the existing dynamic dataset store. It never writes to
`datasets`, `dataset_schema` or `dataset_rows`, never touches Tally Live data
and never calls the AI query engine.
"""
