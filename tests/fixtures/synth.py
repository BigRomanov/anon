"""Synthetic client documents with planted private values.

Nothing here is real: every person, account and fund is generated from a fixed Faker seed. The
manifest lists every planted private value (must be replaced) and public value (must be kept), so
tests can assert both directions.

Usage: ``uv run python -m fixtures.synth <out_dir>`` from the ``tests`` directory.
"""

from __future__ import annotations

import csv
import json
import random
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

import reportlab
from faker import Faker
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from anon.fakes.checksums import aba_check_digit, iban_check_digits

SEED = 20261125

FONT_DIR = Path(reportlab.__file__).parent / "fonts"
pdfmetrics.registerFont(TTFont("Vera", str(FONT_DIR / "Vera.ttf")))
pdfmetrics.registerFont(TTFont("VeraBd", str(FONT_DIR / "VeraBd.ttf")))

FUND = "Meridian Growth Partners IV, L.P."
GP = "Meridian Capital Management LLC"
ADMINISTRATOR = "Northbridge Fund Services"
BANK = "First Harbor Bank, N.A."
PUBLIC_VALUES = [FUND, GP, ADMINISTRATOR, BANK]
# Review scenario: the classifier is unsure about the administrator's staff member (public), and misses
# the first investor's beneficiary (private), which the reviewer has to add by hand.
STAFF = "Dana Whitfield"
BENEFICIARY = "Theo Marsh"


@dataclass
class Investor:
    given: str
    surname: str
    street: str
    city_line: str
    email: str
    ssn: str
    dob: str
    lp_id: str
    account: str
    bank_account: str
    routing: str
    iban: str
    trust: str
    trust_ein: str
    commitment: int
    called: int

    @property
    def name(self) -> str:
        return f"{self.given} {self.surname}"

    def private_values(self) -> dict[str, str]:
        return {
            "person": self.name,
            "address": self.street,
            "email": self.email,
            "ssn": self.ssn,
            "dob": self.dob,
            "lp_id": self.lp_id,
            "account": self.account,
            "bank_account": self.bank_account,
            "iban": self.iban,
            "investing_entity": self.trust,
            "ein": self.trust_ein,
        }


@dataclass
class Manifest:
    files: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def add(self, name: str, private: list[str], public: list[str]) -> None:
        self.files[name] = {"private": private, "public": public}


def make_investors(count: int = 3) -> list[Investor]:
    fake = Faker("en_US")
    fake.seed_instance(SEED)
    rng = random.Random(SEED)
    investors = []
    for _ in range(count):
        given, surname = fake.first_name(), fake.last_name()
        routing8 = "0260" + f"{rng.randint(0, 9999):04d}"
        bban = "NWBK" + f"{rng.randint(0, 999999):06d}" + f"{rng.randint(0, 99999999):08d}"
        commitment = rng.choice([250_000, 500_000, 1_000_000, 2_500_000])
        investors.append(Investor(
            given=given,
            surname=surname,
            street=fake.street_address(),
            city_line=f"{fake.city()}, {fake.state_abbr()} {fake.zipcode()}",
            email=f"{given.lower()}.{surname.lower()}@gmail.com",
            ssn=f"{rng.randint(100, 665):03d}-{rng.randint(1, 99):02d}-{rng.randint(1, 9999):04d}",
            dob=fake.date_of_birth(minimum_age=40, maximum_age=80).strftime("%m/%d/%Y"),
            lp_id=f"LP-{rng.randint(1, 99999):05d}",
            account=f"{rng.randint(1000, 9999)}-{rng.randint(100000, 999999)}",
            bank_account=f"{rng.randint(10**9, 10**10 - 1)}",
            routing=routing8 + aba_check_digit(routing8),
            iban="GB" + iban_check_digits("GB", bban) + bban,
            trust=f"{surname} Family Trust",
            trust_ein=f"{rng.randint(10, 99)}-{rng.randint(1000000, 9999999)}",
            commitment=commitment,
            called=commitment // 10,
        ))
    return investors


def _signature(canvas: Canvas, x: float, y: float, rng: random.Random) -> None:
    path = canvas.beginPath()
    path.moveTo(x, y)
    for i in range(4):
        path.curveTo(
            x + 15 * i + rng.uniform(5, 15), y + rng.uniform(8, 18),
            x + 15 * i + rng.uniform(10, 20), y - rng.uniform(4, 10),
            x + 15 * (i + 1), y + rng.uniform(-2, 4),
        )
    canvas.setLineWidth(1.1)
    canvas.drawPath(path, stroke=1, fill=0)


def capital_call_pdf(investor: Investor, path: Path, call_number: int) -> None:
    canvas = Canvas(str(path), pagesize=LETTER, pageCompression=1)
    canvas.setAuthor(investor.name)
    canvas.setTitle(f"Capital Call Notice {call_number} - {investor.lp_id}")
    canvas.setSubject(FUND)
    _width, height = LETTER

    canvas.setFont("VeraBd", 14)
    canvas.drawString(72, height - 72, GP)
    canvas.setFont("Vera", 9)
    canvas.drawString(72, height - 86, f"Administered by {ADMINISTRATOR}")

    canvas.setFont("VeraBd", 12)
    canvas.drawString(72, height - 130, f"Capital Call Notice No. {call_number}")
    salutation = canvas.beginText(72, height - 145)     # one text object, three runs on the same line
    salutation.setFont("Vera", 10)
    salutation.textOut("Dear ")
    salutation.setFont("VeraBd", 10)
    salutation.textOut(investor.name)
    salutation.setFont("Vera", 10)
    salutation.textOut(", please fund your share of this call by 15 April 2026.")
    canvas.drawText(salutation)
    canvas.setFont("Vera", 10)
    lines = [
        f"To: {investor.name}",
        f"    {investor.trust}",
        f"    {investor.street}",
        f"    {investor.city_line}",
        f"Email: {investor.email}",
        *([f"Beneficiary: {BENEFICIARY}"] if call_number == 1 else []),
        "",
        f"Fund: {FUND}",
        f"Investor ID: {investor.lp_id}",
        f"Custodian account: ****{investor.account[-4:]}",
        f"Tax ID (trust): {investor.trust_ein}",
        "",
        f"Total commitment:        ${investor.commitment:,.2f}",
        f"This call ({10}%):           ${investor.called:,.2f}",
        f"Unfunded after call:     ${investor.commitment - investor.called:,.2f}",
        "",
        "Wire instructions (investor bank on file):",
        f"    Bank: {BANK}",
        f"    ABA routing: {investor.routing}",
        f"    Account: {investor.bank_account}",
        f"    IBAN: {investor.iban}",
    ]
    y = height - 160
    for line in lines:
        canvas.drawString(72, y, line)
        y -= 15

    y -= 30
    canvas.drawString(72, y, "Acknowledged by:")
    _signature(canvas, 170, y + 2, random.Random(investor.lp_id))
    canvas.drawString(360, y, f"Prepared by: {STAFF}")
    canvas.line(165, y - 4, 330, y - 4)
    canvas.setFont("Vera", 8)
    canvas.drawString(165, y - 14, f"Signature - {investor.name}")
    canvas.showPage()
    canvas.save()


def holdings_xlsx(investors: list[Investor], path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Holdings"
    ws.append(["Investor", "Investing entity", "Account number", "Fund", "Commitment", "Called"])
    for inv in investors:
        ws.append([inv.name, inv.trust, int(inv.account.replace("-", "")), FUND, inv.commitment, inv.called])
    ws["A2"].comment = Comment(f"Primary contact: {investors[0].email}; beneficiary {BENEFICIARY}", "Advisor")
    for row in range(2, len(investors) + 2):
        ws.cell(row=row, column=5).number_format = "#,##0"
        ws.cell(row=row, column=6).number_format = "#,##0"
    chart = BarChart()
    chart.title = "Commitment by investor"
    chart.add_data(Reference(ws, min_col=5, min_row=1, max_row=len(investors) + 1), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=len(investors) + 1))
    ws.add_chart(chart, "H2")
    wb.properties.creator = investors[0].name
    wb.save(path)


def transactions_csv(investors: list[Investor], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Date", "Account", "Investor", "Fund", "Type", "Amount"])
        for inv in investors:
            writer.writerow(["2026-03-15", inv.account, inv.name, FUND, "Capital call", f"{inv.called:.2f}"])
            writer.writerow(["2026-09-30", inv.account, inv.name, FUND, "Distribution", f"{inv.called // 4:.2f}"])


def build(out_dir: Path) -> Manifest:
    out_dir.mkdir(parents=True, exist_ok=True)
    investors = make_investors()
    manifest = Manifest()

    for i, inv in enumerate(investors, start=1):
        name = f"capital_call_{i}.pdf"
        capital_call_pdf(inv, out_dir / name, call_number=i)
        private = [inv.name, inv.trust, inv.street, inv.email, inv.lp_id, f"****{inv.account[-4:]}",
                   inv.trust_ein, inv.bank_account, inv.iban]
        manifest.add(name, private=private, public=[FUND, GP, ADMINISTRATOR, BANK, f"{inv.commitment:,.2f}"])

    holdings_xlsx(investors, out_dir / "holdings.xlsx")
    manifest.add(
        "holdings.xlsx",
        private=[v for inv in investors for v in (inv.name, inv.trust, inv.account.replace("-", ""))]
        + [investors[0].email],
        public=[FUND],
    )

    transactions_csv(investors, out_dir / "transactions.csv")
    manifest.add(
        "transactions.csv",
        private=[v for inv in investors for v in (inv.name, inv.account)],
        public=[FUND],
    )

    payload = {"seed": SEED, "investors": [asdict(inv) for inv in investors], "files": manifest.files,
               "review": {"staff": STAFF, "missed": BENEFICIARY, "missed_in": ["capital_call_1.pdf", "holdings.xlsx"]}}
    (out_dir / "manifest.json").write_text(json.dumps(payload, indent=2))
    return manifest


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "synthetic")
    build(target)
    print(f"Wrote synthetic fixtures to {target}")
