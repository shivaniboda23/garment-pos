"""Historical bill response and item snapshot coverage."""

import importlib.util
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import Column, MetaData, String, Table, create_engine, func, select
from sqlalchemy.orm import Session
from fastapi import HTTPException

import app.models
from app.crud import billing as billing_crud
from app.api.routes import billing as billing_routes
from app.models.customer import Customer
from app.models.payment import Payment
from app.models.sale_return import SaleReturn
from app.models.bill import Bill
from app.models.bill_item import BillItem
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.sale import Sale
from app.models.stock import Stock
from app.schemas.billing import (
    BillCreate,
    BillItemCreate,
    BillResponse,
    PaymentCreate,
)


BACKEND_ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (
    BACKEND_ROOT
    / "alembic"
    / "canonical_versions"
    / "d7b31a9c4e62_historical_bill_item_snapshots.py"
)


def _response_data():
    return {
        "id": 5,
        "sale_id": 9,
        "invoice_number": "INV-5",
        "customer_id": 3,
        "receipt_customer_name": "Original Customer",
        "receipt_customer_phone": "0000000000",
        "subtotal": "100.00",
        "discount": "0.00",
        "gst": "0.00",
        "grand_total": "100.00",
        "payment_method": "Cash",
        "payment_status": "Paid",
        "bill_status": "Completed",
        "remarks": None,
        "created_at": datetime(2025, 4, 12, 9, 30, tzinfo=timezone.utc),
        "items": [
            {
                "id": 7,
                "variant_id": 8,
                "product_id": 2,
                "receipt_sku": "ORIGINAL-SKU",
                "receipt_product_name": "Original Jacket",
                "receipt_size": "M",
                "receipt_color": "Olive",
                "ordered_qty": 1,
                "delivered_qty": 1,
                "pending_qty": 0,
                "k_quantity": 1,
                "r_quantity": 0,
                "k_delivered_qty": 1,
                "r_delivered_qty": 0,
                "selling_price": "100.00",
                "discount": "0.00",
                "gst_percentage": "0.00",
                "gst": "0.00",
                "total": "100.00",
                "item_status": "Delivered",
            }
        ],
        "payments": [
            {"id": 1, "payment_method": "Cash", "amount": "100.00"}
        ],
    }


class _FakeQuery:
    def __init__(self, result):
        self.result = result

    def join(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        return self

    def with_for_update(self, *args, **kwargs):
        return self

    def first(self):
        return self.result


class _FakeSession:
    """Keep the bill-creation test isolated from any configured database."""

    def __init__(self, variant, product, stock, customer=None):
        self.customer = customer
        self.variant = variant
        self.product = product
        self.stock = stock
        self.added = []

    def query(self, *entities):
        if entities == (ProductVariant, Product):
            return _FakeQuery((self.variant, self.product))
        if entities == (Customer,):
            return _FakeQuery(self.customer)
        if entities == (Stock,):
            return _FakeQuery(self.stock)
        if entities in ((Bill,), (Sale,)):
            return _FakeQuery(None)
        raise AssertionError(f"Unexpected query: {entities!r}")

    def add(self, entity):
        self.added.append(entity)

    def flush(self):
        for entity in self.added:
            if isinstance(entity, Sale) and entity.id is None:
                entity.id = 9
            elif isinstance(entity, Bill) and entity.id is None:
                entity.id = 10

    def commit(self):
        pass

    def refresh(self, entity):
        pass

    def rollback(self):
        pass


class HistoricalBillDetailsTests(unittest.TestCase):
    def test_response_includes_creation_date_and_saved_item_snapshots(self):
        created_at = datetime(2025, 4, 12, 9, 30, tzinfo=timezone.utc)
        data = _response_data()
        response = BillResponse.model_validate(data)

        self.assertEqual(created_at, response.created_at)
        serialized = response.model_dump(mode="json")
        self.assertEqual(
            created_at,
            datetime.fromisoformat(
                serialized["created_at"].replace("Z", "+00:00")
            ),
        )
        self.assertEqual(
            {
                "receipt_product_name": "Original Jacket",
                "receipt_size": "M",
                "receipt_color": "Olive",
            },
            {
                field: serialized["items"][0][field]
                for field in (
                    "receipt_product_name",
                    "receipt_size",
                    "receipt_color",
                )
            },
        )

    def test_legacy_and_null_snapshot_fields_serialize(self):
        data = _response_data()
        data.pop("created_at")
        for field in (
            "receipt_product_name",
            "receipt_size",
            "receipt_color",
        ):
            data["items"][0].pop(field)

        legacy = BillResponse.model_validate(data)
        self.assertIsNone(legacy.created_at)
        self.assertIsNone(legacy.receivable)
        self.assertIsNone(legacy.items[0].receipt_product_name)
        self.assertIsNone(legacy.items[0].receipt_size)
        self.assertIsNone(legacy.items[0].receipt_color)

        data["created_at"] = None
        for field in (
            "receipt_product_name",
            "receipt_size",
            "receipt_color",
        ):
            data["items"][0][field] = None

        null_snapshots = BillResponse.model_validate(data)
        self.assertIsNone(null_snapshots.created_at)
        self.assertIsNone(null_snapshots.items[0].receipt_product_name)
        self.assertIsNone(null_snapshots.items[0].receipt_size)
        self.assertIsNone(null_snapshots.items[0].receipt_color)

    def test_snapshot_model_columns_are_nullable_with_expected_lengths(self):
        for field, length in (
            ("receipt_product_name", 200),
            ("receipt_size", 20),
            ("receipt_color", 50),
        ):
            column = BillItem.__table__.c[field]
            self.assertTrue(column.nullable)
            self.assertIsInstance(column.type, String)
            self.assertEqual(length, column.type.length)

    def test_new_bills_capture_product_name_size_and_color(self):
        product = Product(
            id=4,
            shop_id=1,
            product_name="Original Jacket",
            gst_percentage=Decimal("5"),
        )
        variant = ProductVariant(
            id=8,
            product_id=4,
            size="M",
            color="Olive",
            sku="SKU-8",
            cost_price=Decimal("30"),
            selling_price=Decimal("50"),
        )
        stock = Stock(variant_id=8, k_stock=2, r_stock=0)
        db = _FakeSession(variant, product, stock)
        request = BillCreate(
            items=[
                BillItemCreate(
                    variant_id=8,
                    ordered_qty=1,
                    k_quantity=1,
                    selling_price=Decimal("50"),
                )
            ],
            payments=[
                PaymentCreate(
                    payment_mode="Cash",
                    amount=Decimal("52.50"),
                )
            ],
        )

        with patch.object(billing_crud, "get_bill_by_id", return_value=None):
            billing_crud.create_bill(db=db, shop_id=1, data=request)

        saved_items = [entity for entity in db.added if isinstance(entity, BillItem)]
        self.assertEqual(1, len(saved_items))
        self.assertEqual("Original Jacket", saved_items[0].receipt_product_name)
        self.assertEqual("M", saved_items[0].receipt_size)
        self.assertEqual("Olive", saved_items[0].receipt_color)

    def test_migration_adds_only_the_nullable_item_snapshot_columns(self):
        spec = importlib.util.spec_from_file_location("historical_bill_items", MIGRATION)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        self.assertEqual("d7b31a9c4e62", module.revision)
        self.assertEqual("c8f0a2d4e6b1", module.down_revision)
        with patch.object(module.op, "add_column") as add_column:
            module.upgrade()

        expected = {
            "receipt_product_name": 200,
            "receipt_size": 20,
            "receipt_color": 50,
        }
        self.assertEqual(3, add_column.call_count)
        calls = {call.args[1].name: call for call in add_column.call_args_list}
        self.assertEqual(set(expected), set(calls))
        for name, length in expected.items():
            call = calls[name]
            self.assertEqual("bill_items", call.args[0])
            self.assertEqual("public", call.kwargs["schema"])
            column = call.args[1]
            self.assertTrue(column.nullable)
            self.assertIsInstance(column.type, String)
            self.assertEqual(length, column.type.length)

        with self.assertRaisesRegex(RuntimeError, "must not be deleted"):
            module.downgrade()



class HistoricalBillReceivableTests(unittest.TestCase):
    """Exercise the real receivable queries against disposable in-memory tables.

    No configured engine, business database, or migrations are used. Only the
    columns needed by the mapped queries are copied, without PostgreSQL DDL.
    """

    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        metadata = MetaData()
        self.tables = {}
        for model in (Sale, Payment, SaleReturn):
            self.tables[model] = Table(
                model.__tablename__, metadata,
                *(Column(c.name, c.type, primary_key=c.primary_key)
                  for c in model.__table__.columns),
            )
        metadata.create_all(self.engine)
        self.db = Session(self.engine, autoflush=False)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)

    def assert_detail(self, paid, returned, payable, due, refundable, status):
        data = _response_data()
        data.update(grand_total="1000.00", subtotal="1000.00", payment_status="Pending")
        data["payments"] = ([{"id": 1, "payment_method": "UPI", "amount": str(paid)}]
                            if paid else [])
        bill = SimpleNamespace(**data, shop_id=1)
        self.db.execute(self.tables[Sale].insert(), [
            {"id": 9, "shop_id": 1, "customer_id": 3},
            {"id": 10, "shop_id": 1, "customer_id": 3},
        ])
        # Another bill's payment must never net against this bill.
        payments = [{"id": 2, "bill_id": 99, "amount": 999, "payment_method": "Cash"}]
        if paid:
            payments.append({"id": 1, "bill_id": 5, "amount": paid, "payment_method": "UPI"})
        self.db.execute(self.tables[Payment].insert(), payments)
        self.db.execute(self.tables[SaleReturn].insert(), [
            {"id": 1, "shop_id": 1, "sale_id": 9, "refund_amount": returned, "status": "Completed"},
            {"id": 2, "shop_id": 1, "sale_id": 9, "refund_amount": 800, "status": "Pending"},
            {"id": 3, "shop_id": 2, "sale_id": 9, "refund_amount": 800, "status": "Completed"},
            {"id": 4, "shop_id": 1, "sale_id": 10, "refund_amount": 800, "status": "Completed"},
        ])
        self.db.commit()
        with patch.object(billing_routes, "get_bill_by_id", return_value=bill) as lookup:
            response = billing_routes.bill_details(5, self.db, SimpleNamespace(shop_id=1))
        lookup.assert_called_once_with(db=self.db, bill_id=5, shop_id=1)
        state = response.model_dump(mode="json")["receivable"]
        for field, expected in {
            "original_total": 1000, "payments": paid, "completed_returns": returned,
            "effective_obligation": payable, "due": due, "refundable_entitlement": refundable,
        }.items():
            self.assertEqual(Decimal(str(expected)), Decimal(state[field]), field)
        self.assertEqual(status, state["payment_status"])
        self.assertEqual(status, response.payment_status)
        self.assertEqual(Decimal("1000.00"), response.grand_total)
        self.assertEqual("1000.00", bill.grand_total)
        self.assertEqual("Pending", bill.payment_status)  # No ORM status write.
        self.assertFalse(self.db.new)
        self.assertFalse(self.db.dirty)
        self.assertEqual(len(payments), self.db.scalar(select(func.count()).select_from(self.tables[Payment])))
        self.assertEqual(4, self.db.scalar(select(func.count()).select_from(self.tables[SaleReturn])))

    def test_bill_without_returns(self):
        self.assert_detail(500, 0, 1000, 500, 0, "Partial")

    def test_partial_return_with_outstanding_due(self):
        self.assert_detail(500, 300, 700, 200, 0, "Partial")

    def test_fully_paid_bill_with_refundable_balance(self):
        self.assert_detail(1000, 300, 700, 0, 300, "Paid")

    def test_full_return(self):
        self.assert_detail(1000, 1000, 0, 0, 1000, "Paid")

    def test_return_above_total_keeps_original_invoice(self):
        self.assert_detail(500, 1200, 0, 0, 500, "Paid")

    def test_missing_or_other_shop_bill_never_queries_receivable(self):
        with patch.object(billing_routes, "get_bill_by_id", return_value=None), patch.object(
            billing_routes, "get_bill_receivable"
        ) as receivable:
            with self.assertRaises(HTTPException) as error:
                billing_routes.bill_details(5, self.db, SimpleNamespace(shop_id=2))
        self.assertEqual(404, error.exception.status_code)
        receivable.assert_not_called()

    def test_invalid_sale_relationship_does_not_guess_a_balance(self):
        bill = SimpleNamespace(**_response_data(), shop_id=1)
        self.db.execute(self.tables[Sale].insert(), {"id": 9, "shop_id": 2, "customer_id": 3})
        self.db.commit()
        with patch.object(billing_routes, "get_bill_by_id", return_value=bill):
            with self.assertRaises(HTTPException) as error:
                billing_routes.bill_details(5, self.db, SimpleNamespace(shop_id=1))
        self.assertEqual(409, error.exception.status_code)
        self.assertFalse(self.db.dirty)


class HistoricalCustomerSnapshotTests(unittest.TestCase):
    def test_customer_snapshot_includes_an_originally_absent_phone(self):
        # A nonempty saved name is the marker from normal bill creation. A null
        # phone alone is ambiguous (legacy vs absent); partial/manual snapshots
        # cannot be distinguished and must never be backfilled by guessing.
        for phone in (None, "1111111111"):
            with self.subTest(phone=phone):
                customer = Customer(id=3, shop_id=1, customer_name="Original", phone=phone)
                product = Product(id=4, shop_id=1, product_name="Original Jacket", gst_percentage=Decimal("0"))
                variant = ProductVariant(id=8, product_id=4, size="M", color=None,
                                         sku="SKU-8", cost_price=Decimal("30"), selling_price=Decimal("50"))
                stock = Stock(variant_id=8, k_stock=2, r_stock=0)
                db = _FakeSession(variant, product, stock, customer)
                request = BillCreate(customer_id=3, items=[BillItemCreate(
                    variant_id=8, ordered_qty=1, k_quantity=1, selling_price=Decimal("50")
                )], payments=[PaymentCreate(payment_mode="Cash", amount=Decimal("50"))])
                with patch.object(billing_crud, "get_bill_by_id", return_value=None):
                    billing_crud.create_bill(db=db, shop_id=1, data=request)
                bill = next(entity for entity in db.added if isinstance(entity, Bill))
                customer.customer_name = "Changed"
                customer.phone = "9999999999"
                self.assertEqual("Original", bill.receipt_customer_name)
                self.assertEqual(phone, bill.receipt_customer_phone)
                item = next(entity for entity in db.added if isinstance(entity, BillItem))
                self.assertIsNone(item.receipt_color)


if __name__ == "__main__":
    unittest.main()
