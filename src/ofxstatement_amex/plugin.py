# ofxstatement-amex - American Express card statement plugin for ofxstatement
# Copyright (C) 2026  Eduard Ralph
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""
American Express (Germany) card statement parser for ofxstatement.

Reads the monthly statement ("Monatsabrechnung") as laid out by
``pdftotext -layout``: from the PDF (pdftotext, from poppler-utils, is run on
it) or from a ``.txt`` file already extracted that way. Writes a credit-card
statement (``CCSTMTRS``) whose account is the card number printed on the
statement.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from ofxstatement.exceptions import ParseError
from ofxstatement.parser import StatementParser
from ofxstatement.plugin import Plugin
from ofxstatement.statement import CREDIT_CARD_ACCOUNT_TYPE, Statement, StatementLine

from ofxstatement_amex import MEMO_FORMAT_VERSION, plugin_version

logger = logging.getLogger(__name__)

#: The issuer, written as ``<FI><ORG>``/``<FID>`` in the sign-on: the values of
#: American Express's own OFX service. Constant, so a card keeps its identity
#: when the issuing legal entity changes (it did in 2018).
FI_ORG = "AMEX"
FI_ID = "3101"

CURRENCY = "EUR"

# How long before its period a row may be booked and still be posted on the
# period's first day; earlier, the date (or its year) is not trusted.
MAX_OUTSIDE = timedelta(days=7)

# A card number as Amex prints it: all but the last five digits masked.
CARD = r"[xX]{4}-[xX]{6}-\d{5}"
CARD_RE = re.compile(rf"(?<![\w-])({CARD})(?![\w-])")
DATE = r"(?<![\d.])\d\d\.\d\d\.\d\d(?![\d.])"
# An amount as printed (German format). Any number of decimals is matched so
# that one with more than two is refused instead of skipped.
AMOUNT = r"\d[\d.]*,\d+"

# Page header: "Ihre Karten-Nr.  Datum", next line "<name>  <card>  <date>".
CARD_LABEL_RE = re.compile(r"Ihre Karten-Nr\.\s+Datum\s*$")
CARD_DATE_RE = re.compile(rf"(?<![\w-])({CARD})\s+({DATE})\s*$")
PERIOD_RE = re.compile(
    rf"^\s*Abrechnungszeitraum\s+vom\s+({DATE})\s*bis\s+({DATE})\s*$"
)
PERIOD_LABEL_RE = re.compile(r"^\s*Abrechnungszeitraum\b")
SUMMARY_HEADER_RE = re.compile(r"Saldo der letzten\s.*Gutschriften\s.*Neue Belastungen")
SUMMARY_RE = re.compile(
    rf"^\s*({AMOUNT})\s*(CR)?\s*-\s*({AMOUNT})\s*(CR)?\s*\+\s*({AMOUNT})\s*(CR)?"
    rf"\s*=\s*({AMOUNT})\s*(CR)?(?:\s+({AMOUNT})\s*(CR)?)?\s*$"
)
COLUMN_HEADER_RE = re.compile(r"Umsatz vom\s+Buchungsdatum")
EUR_COLUMN = "Betrag EUR"
FX_COLUMN = "Fremdwährung"
# Anything that starts with two day.month dates is a transaction row and must
# be read as one.
ROW_START_RE = re.compile(r"^\s*\d\d\.\d\d\.?\s+\d\d\.\d\d\.?\s")
ROW_RE = re.compile(
    rf"^(\s*(\d\d)\.(\d\d)\s+(\d\d)\.(\d\d)\s+)(.*?\S)\s{{2,}}({AMOUNT})"
    rf"(?:\s+(CR|GUTSCHRIFT))?\s*$"
)
# A credit marker, right-aligned on the line below a row.
MARKER_RE = re.compile(r"(?:^|\s{2,})(CR|GUTSCHRIFT)\s*$")
SUBTOTAL_RE = re.compile(
    rf"^\s*Saldo\s.*?\S\s{{2,}}({AMOUNT})(?:\s+(CR|GUTSCHRIFT))?\s*$"
)
# The heading of a card's section; the card number follows on its own line.
CARDHOLDER_HEADING_RE = re.compile(r"^\s*Saldo des laufenden Monats für\s")
# A section heading names a card holder or kind; a number at its end is a
# subtotal that cannot be read.
HEADING_WITH_NUMBER_RE = re.compile(r"\d\S*\s*$")
SECTION_RE = re.compile(r"^\s*(Saldo\s|Sonstige Transaktionen\s*$)")
# The end of the transaction area of a page: the issuer's imprint, the
# perforation of the payment slip, or the notes page.
REGION_END_RE = re.compile(
    r"^\s*American Express\s.*(S\.A\.|Limited).*\bHRB\s*\d+\s*$"
    r"|^\s*\.{5,}\s*$"
    r"|^\s*Hinweise zu Ihrer Kartenabrechnung\s*$"
)
# A card section's heading names the card: "Karten-Nr. <card>" on a line alone.
SECTION_CARD_RE = re.compile(rf"^\s*Karten-Nr\.\s*({CARD})\s*$")
PAYMENT_RE = re.compile(r"\bERHALTEN\b")


@dataclass
class _Row:
    lineno: int
    booked: tuple[int, int]
    traded: tuple[int, int]
    payee: str
    amount: Decimal  # as printed, positive
    fx: str | None
    credit: bool
    details: list[str] = field(default_factory=list)
    card: str | None = None  # a supplementary card's number


@dataclass
class _Section:
    rows: list[_Row] = field(default_factory=list)
    card: str | None = None
    needs_card: bool = False


def parse_amount(raw: str, lineno: int) -> Decimal:
    """A printed German amount (``1.234,56``) as a Decimal.

    Refuses an amount with other than two decimals: a sub-cent amount cannot
    be booked, and rounding it would change the statement.
    """
    whole, _, cents = raw.rpartition(",")
    if len(cents) != 2:
        raise ParseError(
            lineno,
            f"amount {raw!r} does not have exactly two decimals; sub-cent "
            "amounts are refused rather than rounded",
        )
    if not re.fullmatch(r"\d{1,3}(\.\d{3})*|\d+", whole):
        raise ParseError(lineno, f"amount {raw!r} cannot be read")
    return Decimal(whole.replace(".", "") + "." + cents)


def _date(raw: str, lineno: int) -> datetime:
    try:
        return datetime.strptime(raw, "%d.%m.%y")
    except ValueError:
        raise ParseError(lineno, f"date {raw!r} is not a valid date") from None


def _nearest(
    day: int, month: int, start: datetime, end: datetime, lineno: int
) -> datetime:
    """The day.month nearest to the period [start, end]."""
    best: tuple[timedelta, datetime] | None = None
    for year in (start.year - 1, start.year, end.year, end.year + 1):
        try:
            d = datetime(year, month, day)
        except ValueError:
            continue
        dist = max(start - d, d - end, timedelta(0))
        if best is None or dist < best[0]:
            best = (dist, d)
    if best is None:
        raise ParseError(lineno, f"date {day:02d}.{month:02d}. is not a valid date")
    return best[1]


def _nearest_to(day: int, month: int, ref: datetime, lineno: int) -> datetime:
    """The day.month nearest to ``ref`` (the transaction date of a booking)."""
    best: tuple[timedelta, datetime] | None = None
    for year in (ref.year - 1, ref.year, ref.year + 1):
        try:
            d = datetime(year, month, day)
        except ValueError:
            continue
        if best is None or abs(d - ref) < best[0]:
            best = (abs(d - ref), d)
    if best is None:
        raise ParseError(lineno, f"date {day:02d}.{month:02d}. is not a valid date")
    return best[1]


def _clean(text: str) -> str:
    return " ".join(text.split())


def make_id(
    booked: datetime, traded: datetime, amount: Decimal, payee: str, memo: str, n: int
) -> str:
    """The transaction ID: 16 hex digits of a SHA-256 (see README).

    The fields are hashed as a JSON array, so no text in them (a ``|``, say)
    can make two different rows hash alike.
    """
    fields = [
        booked.date().isoformat(),
        traded.date().isoformat(),
        str(amount),
        payee,
        memo,
        n,
    ]
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def pdf_text(path: str) -> str:
    """The text of a PDF as ``pdftotext -layout`` lays it out."""
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", os.path.abspath(path), "-"],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        raise ParseError(
            0,
            "pdftotext was not found: install poppler-utils (it lays out the "
            "statement's columns), or convert a text file made with "
            "`pdftotext -layout`",
        ) from None
    if proc.returncode != 0:
        raise ParseError(
            0,
            f"{path!r} could not be read as a PDF (pdftotext exit status {proc.returncode})",
        )
    return proc.stdout.decode("utf-8", errors="replace")


class AmexPlugin(Plugin):
    """American Express card statements (PDF, German)"""

    def get_parser(self, filename: str) -> AmexParser:
        return AmexParser(filename)


class AmexParser(StatementParser[str]):
    """Parse an American Express monthly card statement into OFX."""

    def __init__(self, filename: str) -> None:
        super().__init__()
        self.filename = filename

    # Required by the base class; parse() is overridden entirely.
    def split_records(self) -> Iterator[str]:
        return iter([])

    def parse_record(self, line: str) -> StatementLine | None:  # pragma: no cover
        return None

    def parse(self) -> Statement:
        logger.info(
            "ofxstatement-amex version %s (memo format %d)",
            plugin_version(),
            MEMO_FORMAT_VERSION,
        )
        if self.filename.lower().endswith(".txt"):
            try:
                with open(self.filename, encoding="utf-8") as f:
                    text = f.read()
            except UnicodeDecodeError:
                raise ParseError(
                    0,
                    f"{self.filename!r} is not UTF-8 text: extract it with "
                    "`pdftotext -layout -enc UTF-8`",
                ) from None
            except OSError as exc:
                raise ParseError(
                    0, f"{self.filename!r} cannot be read: {exc.strerror}"
                ) from None
        else:
            text = pdf_text(self.filename)
        self.statement = parse_text(text)
        return self.statement


def parse_text(text: str) -> Statement:
    """Parse the ``pdftotext -layout`` text of a statement."""
    lines = text.replace("\r\n", "\n").split("\n")

    card = _card(text)
    start, end = _period(lines)
    opening, credits, charges, closing = _summary(lines)
    sections = _rows(lines)
    rows = [r for s in sections for r in s.rows]
    for s in sections:
        if s.card and s.card != card:
            # A supplementary card's rows are lines of the account too; the
            # memo names the card they were made with.
            for r in s.rows:
                r.card = s.card

    got_credits = sum((r.amount for r in rows if r.credit), Decimal(0))
    got_charges = sum((r.amount for r in rows if not r.credit), Decimal(0))
    if (got_credits, got_charges) != (credits, charges):
        raise ParseError(
            0,
            f"the {len(rows)} transaction rows read do not add up to the statement's "
            f"totals: credits {got_credits} (stated {credits}), charges "
            f"{got_charges} (stated {charges})",
        )

    stmt = Statement(
        account_id=card, currency=CURRENCY, account_type=CREDIT_CARD_ACCOUNT_TYPE
    )
    stmt.fi_org = FI_ORG
    stmt.fi_id = FI_ID
    # The holder's view: an amount owed to the card issuer is negative.
    stmt.start_balance = -opening
    stmt.end_balance = -closing
    stmt.start_date = start
    stmt.end_date = end

    seen: Counter[tuple] = Counter()
    moved = 0
    for r in rows:
        printed = _nearest(r.booked[0], r.booked[1], start, end, r.lineno)
        traded = _nearest_to(r.traded[0], r.traded[1], printed, r.lineno)
        # Amex lists the odd row booked the day before the period starts.
        # It is this statement's (its balances include it), so it is posted
        # on the period's first day: a consumer that reconciles the lines
        # after the previous statement's closing date then counts it here.
        # The transaction date (DTUSER) is kept as printed.
        if printed > end:
            raise ParseError(
                r.lineno,
                f"a row is booked on {printed.date().isoformat()}, after the "
                "statement period",
            )
        if start - printed > MAX_OUTSIDE:
            raise ParseError(
                r.lineno,
                f"a row is booked on {printed.date().isoformat()}, more than "
                f"{MAX_OUTSIDE.days} days before the statement period",
            )
        booked = max(printed, start)
        if booked != printed:
            moved += 1
        amount = r.amount if r.credit else -r.amount
        memo_parts = (
            ([f"Karten-Nr. {r.card}"] if r.card else [])
            + ([f"Fremdwährung {r.fx}"] if r.fx else [])
            + r.details
        )
        memo = " | ".join(memo_parts)
        key = (booked, traded, amount, r.payee, memo)
        n = seen[key]
        seen[key] += 1
        sl = StatementLine(
            id=make_id(booked, traded, amount, r.payee, memo, n),
            date=booked,
            memo=memo or None,
            amount=amount,
        )
        sl.date_user = traded
        sl.payee = r.payee
        if r.credit:
            sl.trntype = "PAYMENT" if PAYMENT_RE.search(r.payee) else "CREDIT"
        else:
            sl.trntype = "DEBIT"
        stmt.lines.append(sl)

    if moved:
        logger.warning(
            "%d row(s) booked before the statement period %s to %s are posted "
            "on its first day",
            moved,
            start.date().isoformat(),
            end.date().isoformat(),
        )
    logger.info(
        "Done: %d transaction(s), period %s to %s",
        len(stmt.lines),
        start.date().isoformat(),
        end.date().isoformat(),
    )
    return stmt


def _card(text: str) -> str:
    """The card number from the page headers.

    Every page with transactions must name it, and every page the same.
    """
    found: set[str] = set()
    dates: set[datetime] = set()
    lineno = 0
    for page in text.split("\f"):
        lines = page.split("\n")
        has_label = False
        for i, line in enumerate(lines):
            if not CARD_LABEL_RE.search(line):
                continue
            has_label = True
            nxt = next((x for x in lines[i + 1 : i + 3] if x.strip()), "")
            m = CARD_DATE_RE.search(nxt)
            if not m:
                raise ParseError(
                    lineno + i + 2,
                    "no card number and date below 'Ihre Karten-Nr.  Datum'",
                )
            found.add(m.group(1).lower())
            dates.add(_date(m.group(2), lineno + i + 2))
        if not has_label and any(COLUMN_HEADER_RE.search(x) for x in lines):
            raise ParseError(
                lineno + 1,
                "a page with transactions has no card number ('Ihre Karten-Nr.')",
            )
        lineno += len(lines) - 1
    if not found:
        raise ParseError(0, "card number not found: no 'Ihre Karten-Nr.' header")
    if len(found) > 1:
        raise ParseError(0, f"the pages name {len(found)} different card numbers")
    if len(dates) > 1:
        raise ParseError(0, f"the pages name {len(dates)} different statement dates")
    return found.pop()


def _period(lines: list[str]) -> tuple[datetime, datetime]:
    found: set[tuple[datetime, datetime]] = set()
    for i, line in enumerate(lines):
        if not PERIOD_LABEL_RE.search(line):
            continue
        m = PERIOD_RE.search(line)
        if not m:
            raise ParseError(i + 1, "the statement period cannot be read")
        found.add((_date(m.group(1), i + 1), _date(m.group(2), i + 1)))
    if not found:
        raise ParseError(
            0, "statement period ('Abrechnungszeitraum vom … bis …') not found"
        )
    if len(found) > 1:
        raise ParseError(0, "the statement states more than one period")
    start, end = found.pop()
    if start > end:
        raise ParseError(0, "the statement period ends before it starts")
    return start, end


def _summary(lines: list[str]) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Previous balance, credits, new charges, new balance (amounts owed)."""
    found: set[tuple[Decimal, Decimal, Decimal, Decimal]] = set()
    for i, line in enumerate(lines):
        if not SUMMARY_HEADER_RE.search(line):
            continue
        for j in range(i + 1, min(i + 8, len(lines))):
            m = SUMMARY_RE.match(lines[j])
            if not m:
                continue
            if m.group(4) or m.group(6):
                raise ParseError(j + 1, "credits or charges marked CR in the summary")

            def owed(k: int, j: int = j, m: re.Match[str] = m) -> Decimal:
                value = parse_amount(m.group(k), j + 1)
                return -value if m.group(k + 1) else value

            found.add((owed(1), owed(3), owed(5), owed(7)))
            break
    if not found:
        raise ParseError(
            0,
            "balance summary not found (previous balance - credits + new charges "
            "= new balance)",
        )
    if len(found) > 1:
        raise ParseError(0, "the statement states more than one balance summary")
    opening, credits, charges, closing = found.pop()
    if opening - credits + charges != closing:
        raise ParseError(
            0,
            f"the balance summary does not add up: {opening} - {credits} + {charges} "
            f"!= {closing}",
        )
    return opening, credits, charges, closing


def _rows(lines: list[str]) -> list[_Section]:
    """The transaction rows, grouped in the sections the statement subtotals."""
    sections = [_Section()]
    in_region = False
    fx_col: int | None = None
    eur_col = 0
    booking_col = 0
    current: _Row | None = None
    pending_subtotal: tuple[int, Decimal] | None = None

    def close_subtotal(credit: bool) -> None:
        nonlocal pending_subtotal
        assert pending_subtotal is not None
        lineno, value = pending_subtotal
        pending_subtotal = None
        stated = -value if credit else value
        rows = sections[-1].rows
        got = sum((-r.amount if r.credit else r.amount for r in rows), Decimal(0))
        if got != stated:
            raise ParseError(
                lineno,
                f"the {len(rows)} rows of this section add up to {got}, but its "
                f"subtotal is {stated}",
            )
        sections.append(_Section())

    for idx, raw in enumerate(lines):
        lineno = idx + 1
        for page_break, line in enumerate(raw.split("\f")):
            if page_break:
                in_region = False
                current = None
            if pending_subtotal is not None and line.strip():
                # A subtotal's credit marker may be right-aligned on the line
                # below it.
                marker = (
                    line.strip() in ("CR", "GUTSCHRIFT")
                    and len(line.rstrip()) > eur_col
                )
                close_subtotal(marker)
                if marker:
                    continue
            header = COLUMN_HEADER_RE.search(line)
            if header:
                in_region = True
                current = None
                if EUR_COLUMN not in line:
                    raise ParseError(lineno, f"the amount column is not '{EUR_COLUMN}'")
                eur_col = line.find(EUR_COLUMN)
                booking_col = line.find("Buchungsdatum")
                fx = line.find(FX_COLUMN)
                fx_col = fx if 0 <= fx < eur_col else None
                continue
            if not in_region:
                continue
            if REGION_END_RE.match(line):
                in_region = False
                current = None
                continue
            if not line.strip():
                current = None
                continue
            # A row's first date starts left of the "Buchungsdatum" heading;
            # detail lines are indented further.
            if (
                ROW_START_RE.match(line)
                and len(line) - len(line.lstrip()) < booking_col
            ):
                if sections[-1].needs_card and not sections[-1].card:
                    raise ParseError(lineno, "a card section has no card number")
                current = _row(line, lineno, fx_col, eur_col)
                sections[-1].rows.append(current)
                continue
            if SECTION_RE.match(line):
                current = None
                m = SUBTOTAL_RE.match(line)
                if m and len(line[: m.start(1)].rstrip()) > eur_col:
                    raise ParseError(lineno, "a subtotal cannot be read")
                if m and m.end(1) <= eur_col:
                    raise ParseError(
                        lineno, f"a subtotal is not in the '{EUR_COLUMN}' column"
                    )
                if not m and (
                    HEADING_WITH_NUMBER_RE.search(line) or len(line.rstrip()) > eur_col
                ):
                    raise ParseError(lineno, "a subtotal cannot be read")
                if m:
                    value = parse_amount(m.group(1), lineno)
                    pending_subtotal = (lineno, value)
                    if m.group(2):
                        close_subtotal(True)
                else:
                    if sections[-1].rows or sections[-1].card:
                        # A heading: the rows above it (payments, listed
                        # before the first card's section) have no subtotal.
                        sections.append(_Section())
                    if CARDHOLDER_HEADING_RE.match(line):
                        sections[-1].needs_card = True
                continue
            if current is None:
                if line.strip().startswith("Karten-Nr.") and not sections[-1].rows:
                    m = SECTION_CARD_RE.match(line)
                    if not m:
                        raise ParseError(
                            lineno, "a card section's card number cannot be read"
                        )
                    sections[-1].card = m.group(1).lower()
                continue
            m = MARKER_RE.search(line)
            # The marker is right-aligned under the amount; a "CR" further
            # left is text of the details.
            if m and m.end(1) > eur_col and not current.credit:
                current.credit = True
                line = line[: m.start()]
            text = _clean(line)
            if text:
                current.details.append(text)
    if pending_subtotal is not None:
        close_subtotal(False)
    return sections


def _row(line: str, lineno: int, fx_col: int | None, eur_col: int) -> _Row:
    m = ROW_RE.match(line)
    if not m:
        raise ParseError(lineno, "a transaction row cannot be read")
    # Right-aligned under "Betrag EUR": an amount ending left of the
    # heading is in another column, and the row has no EUR amount.
    if m.end(7) <= eur_col:
        raise ParseError(
            lineno, f"a transaction row has no amount under '{EUR_COLUMN}'"
        )
    amount = parse_amount(m.group(7), lineno)
    desc_start = len(m.group(1))
    payee_cells: list[str] = []
    fx: str | None = None
    for cell in re.finditer(r"\S+(?: \S+)*", m.group(6)):
        col_end = desc_start + cell.end()
        if col_end > eur_col:
            # Only the row's amount stands under "Betrag EUR".
            raise ParseError(
                lineno,
                f"a transaction row has more than one amount under '{EUR_COLUMN}'",
            )
        if (
            fx_col is not None
            and col_end >= fx_col
            and re.fullmatch(r"[\d.,]*\d", cell.group())
            and fx is None
        ):
            fx = cell.group()
        elif fx is not None:
            raise ParseError(lineno, "text after the foreign-currency amount")
        else:
            payee_cells.append(cell.group())
    payee = _clean(" ".join(payee_cells))
    if not payee:
        raise ParseError(lineno, "a transaction row has no description")
    return _Row(
        lineno=lineno,
        traded=(int(m.group(2)), int(m.group(3))),
        booked=(int(m.group(4)), int(m.group(5))),
        payee=payee,
        amount=amount,
        fx=fx,
        credit=bool(m.group(8)),
    )
