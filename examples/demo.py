"""Build a small repository with a promotion waiting in it, and print the report whatships makes.

    python examples/demo.py                 # the report, as a pull request comment shows it
    python examples/demo.py --format text   # as the terminal shows it
    python examples/demo.py --keep DIR      # leave the repository in DIR to try the command on

The repository is an online shop with three branches (develop, stage, main). The promotion from
stage to main carries a bit of everything: a migration that drops a column, a rename in the
Terraform files nobody declared, a new setting, a commit that skipped review, and a hotfix on
production that never came back. The report in the README is the output of this script.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from whatships.config import Config
from whatships.gitrepo import Repo
from whatships.render import markdown, text
from whatships.report import build

INITIAL = """from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Order",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("reference", models.CharField(max_length=20)),
                ("legacy_ref", models.CharField(max_length=20, blank=True)),
                ("status", models.CharField(max_length=10, choices=[("new", "New"), ("paid", "Paid")])),
                ("created", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
"""
DROP_LEGACY = """from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0001_initial")]
    operations = [
        migrations.RemoveField(model_name="order", name="legacy_ref"),
        migrations.AlterField(
            model_name="order",
            name="status",
            field=models.CharField(max_length=10, choices=[("new", "New"), ("paid", "Paid"), ("refunded", "Refunded")]),
        ),
        migrations.AddIndex(model_name="order", index=models.Index(fields=["created"], name="orders_created_idx")),
    ]
"""
REFUNDS = """from django.db import migrations, models


def backfill_totals(apps, schema_editor):
    Order = apps.get_model("orders", "Order")
    Order.objects.filter(total=None).update(total=0)


class Migration(migrations.Migration):
    dependencies = [("orders", "0002_drop_legacy_ref")]
    operations = [
        migrations.CreateModel(
            name="Refund",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("amount", models.DecimalField(max_digits=10, decimal_places=2)),
            ],
        ),
        migrations.AddField(model_name="refund", name="order", field=models.ForeignKey(on_delete=models.CASCADE, to="orders.order")),
        migrations.AddField(model_name="order", name="total", field=models.DecimalField(max_digits=10, decimal_places=2, null=True)),
        migrations.RunPython(backfill_totals, migrations.RunPython.noop),
    ]
"""
INFRA = """terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

variable "environment" {
  type = string
}

resource "aws_db_instance" "shop" {
  identifier     = "shop-${var.environment}"
  engine         = "postgres"
  instance_class = "db.t3.medium"

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket" "invoices" {
  bucket = "shop-invoices-${var.environment}"
}

resource "aws_sqs_queue" "emails" {
  name                       = "emails"
  visibility_timeout_seconds = 30
}
"""
INFRA_AFTER = """terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

variable "environment" {
  type = string
}

variable "refund_worker_count" {
  type = number
}

resource "aws_db_instance" "shop" {
  identifier     = "shop-${var.environment}"
  engine         = "postgres"
  instance_class = "db.r6g.large"

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket" "invoice_archive" {
  bucket = "shop-invoices-${var.environment}"
}

resource "aws_sqs_queue" "emails" {
  name                       = "emails"
  visibility_timeout_seconds = 120
}

resource "aws_sqs_queue" "refunds" {
  name = "refunds"
}
"""
SETTINGS = 'import os\n\nDATABASE_URL = os.environ["DATABASE_URL"]\n'
SETTINGS_AFTER = (
    SETTINGS
    + 'PAYMENTS_API_KEY = os.environ["PAYMENTS_API_KEY"]\nREFUND_WINDOW_DAYS = int(os.environ.get("REFUND_WINDOW_DAYS", "30"))\n'
)


class Demo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.clock = 1_750_000_000
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, author: str = "Shop Bot") -> str:
        self.clock += 600
        stamp = f"{self.clock} +0000"
        env = {
            **os.environ,
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_DATE": stamp,
            "GIT_AUTHOR_NAME": author,
            "GIT_AUTHOR_EMAIL": "dev@shop.example",
            "GIT_COMMITTER_NAME": "Shop Bot",
            "GIT_COMMITTER_EMAIL": "bot@shop.example",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        command = ["git", "-C", str(self.path), "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args]
        done = subprocess.run(command, capture_output=True, text=True, env=env, check=True)
        return done.stdout.strip()

    def commit(self, message: str, files: dict[str, str], author: str = "Shop Bot") -> None:
        for name, content in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, author=author)

    def work(self, branch: str, message: str, files: dict[str, str], author: str, start: str = "develop") -> None:
        self.git("checkout", "-q", "-b", branch, start)
        self.commit(message, files, author)

    def merge(self, number: int, branch: str, title: str, into: str) -> None:
        self.git("checkout", "-q", into)
        self.git(
            "merge", "-q", "--no-ff", branch, "-m", f"Merge pull request #{number} from shop/{branch}", "-m", title
        )

    def squash(self, number: int, branch: str, title: str, into: str, author: str) -> None:
        self.git("checkout", "-q", into)
        self.git("merge", "-q", "--squash", branch)
        self.git("commit", "-q", "-m", f"{title} (#{number})", author=author)


def make(path: Path) -> Path:
    """The demo repository at ``path``: ``main`` is production, ``stage`` holds the next promotion."""
    demo = Demo(path)
    demo.commit(
        "The shop as production runs it",
        {
            "apps/orders/migrations/__init__.py": "",
            "apps/orders/migrations/0001_initial.py": INITIAL,
            "apps/orders/views.py": "def order_list(request):\n    return []\n",
            "shop/settings.py": SETTINGS,
            "infra/prod/main.tf": INFRA,
            "requirements.txt": "django>=5.0\n",
            ".env.example": "DATABASE_URL=\n",
        },
    )
    demo.git("checkout", "-q", "-b", "develop")
    demo.git("checkout", "-q", "-b", "stage")

    demo.work(
        "SHOP-101-drop-legacy-ref",
        "Stop using legacy_ref",
        {
            "apps/orders/migrations/0002_drop_legacy_ref.py": DROP_LEGACY,
            "apps/orders/views.py": "def order_list(request):\n    return ['new']\n",
        },
        "Ana Pop",
    )
    demo.merge(41, "SHOP-101-drop-legacy-ref", "Drop the legacy order reference", "develop")

    demo.work(
        "SHOP-87-refunds",
        "Refund model",
        {
            "apps/orders/migrations/0003_refunds.py": REFUNDS,
            "apps/orders/refunds.py": "def refund(order):\n    return order\n",
        },
        "Dan Radu",
    )
    demo.commit(
        "Read the payments key and the refund window",
        {
            "shop/settings.py": SETTINGS_AFTER,
            ".env.example": "DATABASE_URL=\nPAYMENTS_API_KEY=\n",
            "requirements.txt": "django>=5.0\nstripe>=9\n",
        },
        "Dan Radu",
    )
    demo.squash(42, "SHOP-87-refunds", "Refunds", "develop", "Dan Radu")

    demo.work(
        "infra/bigger-database", "Bigger database, refund queue", {"infra/prod/main.tf": INFRA_AFTER}, "Ioana Marin"
    )
    demo.merge(43, "infra/bigger-database", "Bigger database and a queue for refunds", "develop")

    demo.git("checkout", "-q", "develop")
    demo.commit(
        "Fix a typo in the order list",
        {"apps/orders/views.py": "def order_list(request):\n    return ['new', 'paid']\n"},
        "Eve Stan",
    )
    demo.merge(50, "develop", "Release 2025-06", "stage")

    demo.git("checkout", "-q", "main")
    demo.commit(
        "Hotfix: do not crash on an empty basket",
        {"apps/orders/basket.py": "def total(basket):\n    return sum(basket or [])\n"},
        "Ana Pop",
    )
    demo.git("checkout", "-q", "stage")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--format", choices=("markdown", "text"), default="markdown")
    parser.add_argument("--keep", metavar="DIR", help="build the repository there and leave it")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    with tempfile.TemporaryDirectory() as scratch:
        path = make(Path(args.keep) if args.keep else Path(scratch) / "shop")
        config = Config(ticket_url="https://shop.example/tickets/{ticket}", terraform_paths=["infra/prod"])
        report = build(Repo(path), "main", "stage", config)
        sys.stdout.write(markdown.render(report, marker=False) if args.format == "markdown" else text.render(report))
        if args.keep:
            print(f"\nThe repository is in {path}. Try: whatships -C {path} --base main --head stage", file=sys.stderr)


if __name__ == "__main__":
    main()
