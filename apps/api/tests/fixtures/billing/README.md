# Billing export fixtures — NOT REAL BILLS

Every file here is synthetic test data for `app.ops.reconcile_costs`. The numbers,
projects, and account names are made up. They only copy the column layout of each
vendor's billing export so the header detection and normalisation can be tested offline.

Real exports belong in `artifacts/billing/<period>/` (gitignored), never here.
