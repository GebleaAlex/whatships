## What ships: `stage` → `main`

**3 pull requests** · 1 commit without one · **2 database migrations** · **6 infrastructure changes** · **2 new settings**

> [!WARNING]
> **2 things need a look before this is promoted**
>
> - `apps/orders/migrations/0002_drop_legacy_ref.py`: Drops the column of `order.legacy_ref` with its data. Code still running on production from before this promotion fails once the migration has run.
> - `aws_s3_bucket.invoices`: Looks renamed to `aws_s3_bucket.invoice_archive` without a moved block: Terraform destroys this one and creates the other. A `moved` block from `aws_s3_bucket.invoices` to `aws_s3_bucket.invoice_archive` keeps it. It holds data.

*Check:* `main` has 1 commit that `stage` does not (a hotfix, most likely). What was tested on `stage` did not include it: merge `main` back first.

*Check:* 1 commit reached `stage` without a pull request.

### Pull requests (3)

| | Pull request | By | Where | Carries |
|---|---|---|---|---|
| #43 | Bigger database and a queue for refunds | Ioana Marin | infra | infrastructure |
| #42 | Refunds | Dan Radu | (top level), apps/orders, shop | migrations, settings |
| #41 | Drop the legacy order reference [SHOP-101](https://shop.example/tickets/SHOP-101) | Ana Pop | apps/orders | migrations |

### Without a pull request (1)

- `29293e30` Fix a typo in the order list · Eve Stan

### Database migrations (2)

**orders** (Django)

- `0002_drop_legacy_ref` · #41
  - Remove field `order.legacy_ref`
    - **Attention:** Drops the column of `order.legacy_ref` with its data. Code still running on production from before this promotion fails once the migration has run.
  - Alter field `order.status`: choices (no change to the table)
  - Add index `orders_created_idx` on `order`
    - *Check:* On PostgreSQL, building an index on `order` blocks writes to it until done; AddIndexConcurrently does not.
- `0003_refunds` · #42
  - Create model `Refund` (2 fields)
  - Add field `refund.order` (ForeignKey, to orders.order, not null)
  - Add field `order.total` (DecimalField, null)
  - Run Python: `backfill_totals`
    - *Check:* Runs `backfill_totals` against production data; how long it takes depends on the data.

### Infrastructure (6)

*Terraform, read from the files; a plan would say what an apply does.*

**infra/prod**

- **remove** `aws_s3_bucket.invoices` · #43
  - **Attention:** Looks renamed to `aws_s3_bucket.invoice_archive` without a moved block: Terraform destroys this one and creates the other. A `moved` block from `aws_s3_bucket.invoices` to `aws_s3_bucket.invoice_archive` keeps it. It holds data.
- change `aws_db_instance.shop` · #43
  - *Check:* `aws_db_instance.shop` holds data. Whether this is changed in place or replaced shows only in a plan.
  - `instance_class`: `"db.t3.medium"` → `"db.r6g.large"`
- change `aws_sqs_queue.emails` · #43
  - `visibility_timeout_seconds`: `30` → `120`
- add `aws_s3_bucket.invoice_archive` · #43
  - Note: Same content as `aws_s3_bucket.invoices`, which is gone: see that entry.
  - `bucket` = `"shop-invoices-${var.environment}"`
- add `aws_sqs_queue.refunds` · #43
  - `name` = `"refunds"`
- add `var.refund_worker_count` · #43
  - *Check:* `var.refund_worker_count` has no default: every environment has to give it a value, or the plan stops to ask.
  - `type` = `number`

### Settings (2)

Environment variables the code now reads. Found by pattern, so read it as a list to check:

- `PAYMENTS_API_KEY` · **no fallback in the code** · in `shop/settings.py` · #42
- `REFUND_WINDOW_DAYS` · has a fallback · in `shop/settings.py` · #42

### Also changed

- **Dependencies:** `requirements.txt`

### On `main` and not on `stage`

- `75cf0cc7` Hotfix: do not crash on an empty basket · Ana Pop

<sub>whatships 0.1.0 · 75cf0cc7…6835e211 · 7 commits, 8 files changed</sub>
