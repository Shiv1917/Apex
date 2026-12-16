"""Deterministic mock company: suppliers, purchase orders, goods receipts."""

from __future__ import annotations

import re
import string
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from random import Random

from faker import Faker

CENT = Decimal("0.01")
BASE_DATE = date(2026, 11, 2)  # fixed: output must not depend on today's date

NAME_FIRST = [
    "Brightline", "Halden", "Corvus", "Meridian", "Ashworth", "Kestrel", "Larkfield", "Oakham",
    "Penrose", "Quarry", "Ravensby", "Stanmore", "Tarn", "Umber", "Vantage", "Wexcombe", "Yarrow",
    "Zephyr", "Alder", "Blackthorn", "Copperfield", "Dunmore", "Eastgate", "Fenwick", "Granby",
    "Harrow", "Ironbridge", "Juniper", "Kingsway", "Longmere", "Marlow", "Northgate", "Orchard",
    "Pinnacle", "Redcliffe", "Silverdale", "Thornbury", "Upland", "Vale", "Whitmoor",
]  # fmt: skip
NAME_SECOND = [
    "Fasteners",
    "Bearings",
    "Hydraulics",
    "Polymers",
    "Castings",
    "Electrics",
    "Tooling",
    "Packaging",
    "Abrasives",
    "Seals",
    "Pneumatics",
    "Controls",
]
SUFFIX = {
    "GB": ["Ltd", "PLC", "LLP"],
    "DE": ["GmbH"], "NL": ["B.V."], "FR": ["SARL"], "IE": ["Ltd"],
    "US": ["Inc.", "LLC"],
}  # fmt: skip
CATALOGUE = [
    "M6 hex bolt x100", "M8 hex bolt x100", "M10 washer x200", "Deep groove bearing 6204",
    "Needle roller bearing HK1612", "Hydraulic hose 12mm 2m", "Hydraulic pump seal kit",
    "Nitrile O-ring assortment", "PTFE gasket DN50", "Cast iron bracket type B",
    "Aluminium extrusion 40x40 3m", "Stainless threaded rod M12", "Cable gland M20",
    "DIN rail terminal block", "Contactor 24V 3-pole", "Proximity sensor M18",
    "Limit switch roller lever", "Toggle clamp vertical", "Carbide end mill 8mm",
    "Grinding disc 125mm x25", "Sanding belt P120 x10", "Pallet wrap 500mm roll",
    "Corrugated box 400x300x200 x25", "Polypropylene strapping reel", "Pneumatic cylinder 50mm",
    "Solenoid valve 1/4 inch", "Air filter regulator unit", "Push-fit connector 8mm x50",
    "Timing belt 1200-8M", "Roller chain 08B 5m", "Shaft coupling 25mm", "Linear guide rail 600mm",
    "Nylon spacer 10mm x500", "Silicone sealant cartridge", "Anaerobic threadlocker 50ml",
    "Copper busbar 1m", "Heat shrink tubing kit", "Emergency stop button",
    "Panel mount fan 120mm", "Thermal cutoff fuse x20",
]  # fmt: skip
# Per-currency VAT / sales-tax rate printed on the invoice.
TAX_RATE = {"GBP": Decimal("0.20"), "EUR": Decimal("0.21"), "USD": Decimal("0.0825")}


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


@dataclass
class Supplier:
    supplier_id: str
    name: str
    aliases: list[str]
    vat_number: str | None
    country: str
    default_currency: str
    email: str
    bank: dict[str, str | None]
    address: str
    prefix: str
    number_style: int
    next_number: int

    def new_invoice_number(self) -> str:
        n = self.next_number
        self.next_number += 1
        return [f"{self.prefix}-{n}", f"INV-{n:06d}", f"{self.prefix}{n:05d}"][self.number_style]


@dataclass
class POLine:
    po_line_id: str
    line_no: int
    description: str
    quantity: Decimal
    unit_price: Decimal
    received: Decimal = Decimal(0)

    @property
    def line_total(self) -> Decimal:
        return money(self.quantity * self.unit_price)


@dataclass
class PurchaseOrder:
    po_number: str
    supplier_id: str
    currency: str
    status: str
    order_date: date
    lines: list[POLine] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((line.line_total for line in self.lines), Decimal(0))


def _iban(country: str, bban: str) -> str:
    """IBAN with valid mod-97 check digits."""
    digits = "".join(str(int(c, 36)) for c in bban + country + "00")
    return f"{country}{98 - int(digits) % 97:02d}{bban}"


def make_bank(rng: Random, country: str) -> dict[str, str | None]:
    def num(n: int) -> str:
        return str(rng.randint(1, 9)) + "".join(rng.choice(string.digits) for _ in range(n - 1))

    bank: dict[str, str | None] = {"iban": None, "sort_code": None, "account_number": None}
    if country == "GB":
        bank["sort_code"] = f"{rng.randint(20, 89)}-{rng.randint(10, 99)}-{rng.randint(10, 99)}"
        bank["account_number"] = num(8)
    elif country == "US":
        bank["sort_code"] = num(9)  # ABA routing number
        bank["account_number"] = num(10)
    else:
        bban = {
            "DE": lambda: num(18),
            "NL": lambda: "INGB" + num(10),
            "FR": lambda: num(23),
            "IE": lambda: "AIBK" + num(14),
        }[country]()
        bank["iban"] = _iban(country, bban)
    return bank


def make_suppliers(rng: Random, n: int) -> list[Supplier]:
    fake = Faker("en_GB")
    fake.seed_instance(rng.getrandbits(32))
    pairs = [(a, b) for a in NAME_FIRST for b in NAME_SECOND]
    firsts = rng.sample(NAME_FIRST, min(n, len(NAME_FIRST)))
    names = [(f, rng.choice(NAME_SECOND)) for f in firsts]
    spare = [p for p in pairs if p not in names]
    names += rng.sample(spare, n - len(names)) if n > len(names) else []
    suppliers = []
    for i, (first, second) in enumerate(names, 1):
        # At least one supplier per currency zone, then roughly 60/25/15.
        zone = (
            ["GB", "EU", "US"][i - 1] if i <= 3 else rng.choices(["GB", "EU", "US"], [12, 5, 3])[0]
        )
        country = rng.choice(["DE", "NL", "FR", "IE"]) if zone == "EU" else zone
        suffix = rng.choice(SUFFIX[country])
        vat = None
        if country != "US" and rng.random() < 0.8:
            vat = country + "".join(rng.choice(string.digits) for _ in range(9))
        old = rng.choice([s for s in NAME_SECOND if s != second])
        aliases = [f"{first[:3].upper()} {second} Trading", f"{first} & {fake.last_name()} {old}"]
        suppliers.append(
            Supplier(
                supplier_id=f"SUP-{i:03d}",
                name=f"{first} {second} {suffix}",
                aliases=aliases,
                vat_number=vat,
                country=country,
                default_currency={"GB": "GBP", "EU": "EUR", "US": "USD"}[zone],
                email=f"accounts@{first.lower()}-{second.lower()}.example",
                bank=make_bank(rng, country),
                address=re.sub(r"\s*\n\s*", ", ", fake.address()),
                prefix=first[0] + second[0],
                number_style=rng.randrange(3),
                next_number=rng.randint(40, 4000),
            )
        )
    return suppliers


class World:
    def __init__(self, rng: Random, n_suppliers: int):
        if n_suppliers < 3:
            raise ValueError("need at least 3 suppliers (one per currency)")
        self.rng = rng
        self.suppliers = make_suppliers(rng, n_suppliers)
        self.by_id = {s.supplier_id: s for s in self.suppliers}
        self.pos: list[PurchaseOrder] = []
        self.history: list[dict] = []
        self._po_numbers: list[int] = []

    def reserve_po_numbers(self, n: int) -> None:
        self._po_numbers = self.rng.sample(range(100000, 100000 + n * 3), n)

    def pick_supplier(self, currency: str | None = None) -> Supplier:
        currency = currency or self.rng.choices(["GBP", "EUR", "USD"], [70, 20, 10])[0]
        return self.rng.choice([s for s in self.suppliers if s.default_currency == currency])

    def new_po(
        self,
        supplier: Supplier,
        *,
        currency: str | None = None,
        max_total: Decimal | None = Decimal(7500),
        min_total: Decimal = Decimal(40),
        min_lines: int = 1,
        max_lines: int = 8,
        status: str = "OPEN",
        receive: bool = True,
    ) -> PurchaseOrder:
        rng = self.rng
        number = f"PO-{self._po_numbers.pop()}"
        while True:
            lines = []
            descriptions = rng.sample(CATALOGUE, rng.randint(min_lines, max_lines))
            for i, description in enumerate(descriptions, 1):
                price = (
                    Decimal(rng.choice([rng.randint(150, 2500), rng.randint(2500, 18000)])) / 100
                )
                qty = Decimal(rng.choice([rng.randint(2, 20), rng.choice([10, 20, 25, 50, 100])]))
                lines.append(POLine(f"{number}-L{i}", i, description, qty, price))
            po = PurchaseOrder(
                number,
                supplier.supplier_id,
                currency or supplier.default_currency,
                status,
                BASE_DATE - timedelta(days=rng.randint(35, 90)),
                lines,
            )
            if po.total >= min_total and (max_total is None or po.total <= max_total):
                break
        if receive:
            for line in po.lines:
                line.received = line.quantity
        self.pos.append(po)
        return po

    def twin(self, po: PurchaseOrder) -> PurchaseOrder:
        """A second PO nobody could tell apart without the PO number."""
        number = f"PO-{self._po_numbers.pop()}"
        lines = [
            POLine(
                f"{number}-L{x.line_no}",
                x.line_no,
                x.description,
                x.quantity,
                x.unit_price,
                x.received,
            )
            for x in po.lines
        ]
        twin = PurchaseOrder(number, po.supplier_id, po.currency, po.status, po.order_date, lines)
        self.pos.append(twin)
        return twin

    def to_seed(self) -> dict:
        """JSON-ready ERP content: `apex generate` and `apex eval` both load this."""
        receipts = []
        for po in self.pos:
            for line in po.lines:
                if line.received:
                    receipts.append(
                        {
                            "grn_id": f"GRN-{line.po_line_id[3:]}",
                            "po_line_id": line.po_line_id,
                            "qty_received": str(line.received),
                            "received_at": (po.order_date + timedelta(days=14)).isoformat(),
                        }
                    )
        keep = ("supplier_id", "name", "aliases", "vat_number", "country", "default_currency")
        return {
            "suppliers": [
                {k: v for k, v in asdict(s).items() if k in (*keep, "email", "bank")}
                for s in self.suppliers
            ],
            "purchase_orders": [
                {
                    "po_number": po.po_number,
                    "supplier_id": po.supplier_id,
                    "currency": po.currency,
                    "status": po.status,
                    "order_date": po.order_date.isoformat(),
                    "total": str(po.total),
                    "lines": [
                        {
                            "po_line_id": x.po_line_id,
                            "line_no": x.line_no,
                            "description": x.description,
                            "quantity": str(x.quantity),
                            "unit_price": str(x.unit_price),
                            "line_total": str(x.line_total),
                        }
                        for x in po.lines
                    ],
                }
                for po in sorted(self.pos, key=lambda p: p.po_number)
            ],
            "goods_receipts": sorted(receipts, key=lambda r: r["grn_id"]),
            "invoices": self.history,
        }
