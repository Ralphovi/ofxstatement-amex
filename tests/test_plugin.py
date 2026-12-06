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
"""Tests for ofxstatement-amex.

The fixtures in ``samples/`` are synthetic: invented names, merchants, card
numbers, dates and amounts, laid out as ``pdftotext -layout`` lays out the
two statement layouts (the current one, and the one used until mid-2021).
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import subprocess
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from ofxstatement.exceptions import ParseError
from ofxstatement.ofx import OfxWriter
from ofxstatement.statement import CREDIT_CARD_ACCOUNT_TYPE, Statement
from ofxstatement.tool import run

from ofxstatement_amex import MEMO_FORMAT_VERSION
from ofxstatement_amex.plugin import (
    AmexParser,
    AmexPlugin,
    make_id,
    parse_amount,
    parse_text,
)

from .pdfgen import text_to_pdf

SAMPLES = Path(__file__).parent / "samples"
CURRENT = SAMPLES / "amex-current-layout.txt"
OLDER = SAMPLES / "amex-older-layout.txt"
CARD = "xxxx-xxxxxx-00000"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _parse(path: Path) -> Statement:
    return AmexParser(str(path)).parse()


def _replace(text: str, old: str, new: str, count: int = 1) -> str:
    assert text.count(old) >= count, old
    return text.replace(old, new, count)


@pytest.fixture
def current() -> Statement:
    return _parse(CURRENT)


@pytest.fixture
def older() -> Statement:
    return _parse(OLDER)


# ── Parsing ───────────────────────────────────────────────────────────────────


def test_plugin_returns_parser():
    parser = AmexPlugin(None, {}).get_parser("statement.pdf")  # type: ignore[arg-type]
    assert isinstance(parser, AmexParser)


def test_current_layout(current):
    assert current.account_type == CREDIT_CARD_ACCOUNT_TYPE
    assert current.currency == "EUR"
    assert len(current.lines) == 9
    assert [str(line.amount) for line in current.lines] == [
        "250.00",
        "-4.50",
        "-3.20",
        "-3.20",
        "-112.34",
        "50.00",
        "-321.39",
        "-40.00",
        "-12.00",
    ]


def test_older_layout(older):
    assert older.account_type == CREDIT_CARD_ACCOUNT_TYPE
    assert [str(line.amount) for line in older.lines] == [
        "20.00",
        "-10.00",
        "15.00",
        "-50.00",
    ]
    assert [line.trntype for line in older.lines] == [
        "PAYMENT",
        "DEBIT",
        "CREDIT",
        "DEBIT",
    ]


# ── Balances and period ───────────────────────────────────────────────────────


def test_balances_are_the_statements_and_owed_is_negative(current):
    # Summary: 250,00 - 300,00 + 496,63 = 446,63 owed.
    assert current.start_balance == Decimal("-250.00")
    assert current.end_balance == Decimal("-446.63")


def test_credit_balances_marked_cr_are_positive(older):
    # Summary: 35,00 CR - 35,00 + 60,00 = 10,00 CR.
    assert older.start_balance == Decimal("35.00")
    assert older.end_balance == Decimal("10.00")


@pytest.mark.parametrize("path", [CURRENT, OLDER], ids=["current", "older"])
def test_lines_reconcile_with_the_balances(path):
    stmt = _parse(path)
    total = sum((line.amount for line in stmt.lines), Decimal(0))
    assert stmt.start_balance + total == stmt.end_balance
    stmt.assert_valid()


def test_period_is_the_statements_not_the_lines(older):
    assert older.start_date == datetime(2030, 6, 5)
    assert older.end_date == datetime(2030, 7, 4)
    dates = [line.date for line in older.lines]
    assert min(dates) > older.start_date
    assert max(dates) < older.end_date


def test_period_is_written_as_dtstart_and_dtend(older):
    xml = OfxWriter(older).toxml()
    assert "<DTSTART>20300605</DTSTART>" in xml
    assert "<DTEND>20300704</DTEND>" in xml
    assert "<DTASOF>20300704000000</DTASOF>" in xml


def test_row_booked_the_day_before_the_period_is_posted_on_its_first_day(
    current, caplog
):
    bakery = current.lines[1]
    assert bakery.date == datetime(2031, 2, 3)  # printed: 02.02.
    assert bakery.date_user == datetime(2031, 2, 1)
    with caplog.at_level(logging.WARNING):
        _parse(CURRENT)
    assert "1 row(s) booked before the statement period" in caplog.text


def test_row_booked_far_outside_the_period_fails():
    text = _replace(
        _text(CURRENT), "01.02             02.02", "01.01             02.01"
    )
    with pytest.raises(
        ParseError, match="more than 7 days before the statement period"
    ):
        parse_text(text)


def test_row_booked_after_the_period_fails():
    text = _replace(
        _text(CURRENT), "28.02             01.03", "02.03             03.03"
    )
    with pytest.raises(ParseError, match="after the statement period"):
        parse_text(text)


def test_transaction_date_after_the_booking_date_stays_in_its_year():
    text = _replace(
        _text(CURRENT), "13.02             14.02", "15.02             14.02"
    )
    stmt = parse_text(text)
    assert stmt.lines[2].date == datetime(2031, 2, 14)
    assert stmt.lines[2].date_user == datetime(2031, 2, 15)


def test_dates_across_the_year_end():
    text = _text(OLDER).replace(
        "vom 05.06.30 bis 04.07.30", "vom 05.12.30 bis 04.01.31"
    )
    text = text.replace("18.06             19.06", "30.12             31.12")
    text = text.replace("01.07             01.07", "02.01             02.01")
    text = text.replace("15.06             15.06", "15.12             15.12")
    text = text.replace("20.06             21.06", "20.12             21.12")
    stmt = parse_text(text)
    assert [line.date for line in stmt.lines] == [
        datetime(2030, 12, 15),
        datetime(2030, 12, 31),
        datetime(2030, 12, 21),
        datetime(2031, 1, 2),
    ]


# ── Identity ──────────────────────────────────────────────────────────────────


def test_card_identity_is_the_card_number_on_the_statement(current, older):
    assert current.account_id == CARD
    assert older.account_id == CARD


def test_issuer_in_fi_and_card_statement_form(current):
    xml = OfxWriter(current).toxml()
    assert "<FI><ORG>AMEX</ORG><FID>3101</FID></FI>" in xml
    assert "<CCSTMTRS>" in xml
    assert f"<CCACCTFROM><ACCTID>{CARD}</ACCTID></CCACCTFROM>" in xml
    assert "BANKACCTFROM" not in xml
    assert "<LEDGERBAL><BALAMT>-446.63</BALAMT>" in xml


def test_supplementary_card_rows_are_lines_of_the_account(current):
    book = current.lines[-1]
    assert book.amount == Decimal("-12.00")
    assert book.memo == "Karten-Nr. xxxx-xxxxxx-00002"


def test_missing_card_number_fails():
    text = _text(CURRENT).replace("Ihre Karten-Nr.                      Datum", "Datum")
    text = text.replace("Ihre Karten-Nr.", "")
    with pytest.raises(ParseError, match="has no card number"):
        parse_text(text)


def test_page_with_transactions_but_no_card_header_fails():
    page1, page2 = _text(CURRENT).split("\f")
    page2 = page2.replace("Ihre Karten-Nr.", "Ihre Kartennummer")
    with pytest.raises(ParseError, match="page with transactions has no card number"):
        parse_text(page1 + "\f" + page2)


def test_unreadable_supplementary_card_number_fails():
    text = _replace(
        _text(CURRENT), "Karten-Nr. xxxx-xxxxxx-00002", "Karten-Nr. xxxx-xxxxxx-0002"
    )
    with pytest.raises(ParseError, match="card section's card number cannot be read"):
        parse_text(text)


def test_card_header_without_number_fails():
    text = re.sub(r"xxxx-xxxxxx-00000(\s+04\.07\.30)", r"\1", _text(OLDER))
    with pytest.raises(ParseError, match="no card number"):
        parse_text(text)


def test_pages_naming_different_cards_fail():
    text = _text(CURRENT)
    page1, page2 = text.split("\f")
    page2 = re.sub(r"xxxx-xxxxxx-00000(\s+02\.03\.31)", r"xxxx-xxxxxx-00003\1", page2)
    with pytest.raises(ParseError, match="2 different card numbers"):
        parse_text(page1 + "\f" + page2)


# ── Credits and payments ──────────────────────────────────────────────────────


def test_payments_and_credits(current):
    payment, refund = current.lines[0], current.lines[5]
    assert payment.trntype == "PAYMENT"
    assert payment.amount == Decimal("250.00")
    assert refund.trntype == "CREDIT"
    assert refund.amount == Decimal("50.00")
    assert {line.trntype for line in current.lines} == {"PAYMENT", "CREDIT", "DEBIT"}


def test_credit_marker_on_the_row_itself():
    text = re.sub(r"(EXAMPLE SHOP.*15,00)\n\s+CR\n", r"\1  CR\n", _text(OLDER))
    assert "15,00  CR" in text
    stmt = parse_text(text)
    assert stmt.lines[2].amount == Decimal("15.00")


def test_missing_credit_marker_fails_the_totals():
    text = _replace(_text(CURRENT), " " * 152 + "GUTSCHRIFT\n", "\n")
    with pytest.raises(ParseError, match="subtotal"):
        parse_text(text)


# ── Exact amounts ─────────────────────────────────────────────────────────────


def test_parse_amount():
    assert parse_amount("1.234,56", 1) == Decimal("1234.56")
    assert parse_amount("0,05", 1) == Decimal("0.05")
    assert parse_amount("1234,56", 1) == Decimal("1234.56")


@pytest.mark.parametrize("raw", ["4,505", "4,5"])
def test_amount_without_two_decimals_is_refused(raw):
    with pytest.raises(ParseError, match="exactly two decimals"):
        parse_amount(raw, 7)


@pytest.mark.parametrize("raw", ["1.23,45", "12.3456,00"])
def test_malformed_amount_is_refused(raw):
    with pytest.raises(ParseError, match="cannot be read"):
        parse_amount(raw, 7)


def test_sub_cent_row_amount_is_refused():
    text = _replace(_text(CURRENT), "  4,50\n", " 4,505\n")
    with pytest.raises(ParseError, match="sub-cent"):
        parse_text(text)


def test_sub_cent_balance_is_refused():
    text = _replace(_text(CURRENT), "446,63     ", "446,635    ")
    with pytest.raises(ParseError, match="sub-cent"):
        parse_text(text)


def test_amounts_are_written_exactly(current):
    xml = OfxWriter(current, exact_amounts=True).toxml()
    assert "<TRNAMT>-112.34</TRNAMT>" in xml
    assert "<TRNAMT>250.00</TRNAMT>" in xml


# ── Determinism ───────────────────────────────────────────────────────────────


def _convert(src: Path, out: Path, tmp_path: Path) -> bytes:
    rc = run(
        [
            "convert",
            "-c",
            str(tmp_path / "no-config.ini"),
            "-t",
            "amex",
            str(src),
            str(out),
        ]
    )
    assert rc in (0, None)
    return out.read_bytes()


@pytest.mark.parametrize("path", [CURRENT, OLDER], ids=["current", "older"])
def test_two_conversions_are_byte_identical(path, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "0")
    first = _convert(path, tmp_path / "a.ofx", tmp_path)
    second = _convert(path, tmp_path / "b.ofx", tmp_path)
    assert first == second


@pytest.mark.parametrize("path", [CURRENT, OLDER], ids=["current", "older"])
def test_conversion_matches_the_golden_file(path, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "0")
    got = _convert(path, tmp_path / "out.ofx", tmp_path)
    expected = path.with_name(path.name[: -len(".txt")] + ".expected.ofx")
    assert got == expected.read_bytes()


def test_identical_rows_get_distinct_ids(current):
    cafe = [line for line in current.lines if line.payee == "EXAMPLE CAFE MUSTERSTADT"]
    assert len(cafe) == 2
    assert cafe[0].id != cafe[1].id
    ids = [line.id for line in current.lines]
    assert len(set(ids)) == len(ids)


# ── Memo format ───────────────────────────────────────────────────────────────
# Pins the payee/memo format and the IDs derived from it. When one of these
# tests fails, the change is deliberate only with MEMO_FORMAT_VERSION bumped,
# the README and the CHANGELOG updated.


def test_memo_format_version():
    assert MEMO_FORMAT_VERSION == 1


def test_memo_format_is_pinned(current):
    rows = [(line.payee, line.memo, line.id) for line in current.lines]
    assert rows[0] == (
        "ZAHLUNG/ÜBERWEISUNG ERHALTEN BESTEN DANK",
        "Karten-Nr. xxxx-xxxxxx-00000",
        "7bc6705ba368b828",
    )
    assert rows[1] == ("EXAMPLE BAKERY MUSTERSTADT", None, "daca041a75bbddd1")
    assert rows[2] == ("EXAMPLE CAFE MUSTERSTADT", None, "6159c5131563f734")
    assert rows[3] == ("EXAMPLE CAFE MUSTERSTADT", None, "6eb280fd8e8d42e7")
    assert rows[4] == (
        "EXAMPLE HOTEL SAMPLE CITY",
        "Fremdwährung 120.00 | US-Dollar | Referenzwechselkurs 1.0897 + Entgelt in EUR 2,20",
        "7783172e32d4609e",
    )
    assert rows[6] == (
        "EXAMPLE AIRLINE EXAMPLE.COM",
        "Flugschein Nr: 0000000000000 Reisender: MUSTERMANN/MAX | Flugstrecke: AAA - BBB",
        "75c240cbcef37950",
    )


def test_id_is_the_documented_hash(current):
    # README: SHA-256 of the JSON array [DTPOSTED, DTUSER, amount, NAME, MEMO, n].
    def doc_id(n: int) -> str:
        raw = (
            '["2031-02-14","2031-02-13","-3.20","EXAMPLE CAFE MUSTERSTADT","",'
            + f"{n}]"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    assert (current.lines[2].id, current.lines[3].id) == (doc_id(0), doc_id(1))


def test_separator_in_texts_does_not_make_ids_collide():
    day = datetime(2031, 2, 14)
    amount = Decimal("-1.00")
    assert make_id(day, day, amount, "A|B", "C", 0) != make_id(
        day, day, amount, "A", "B|C", 0
    )


def test_older_memo_format_is_pinned(older):
    refund = older.lines[2]
    assert (refund.payee, refund.memo, refund.id) == (
        "EXAMPLE SHOP MUSTERSTADT",
        "Rueckgabe Nr: 0000 Filiale: 0",
        "3f0e2c2847c729ce",
    )


def test_version_log_names_the_memo_format(caplog):
    with caplog.at_level(logging.INFO):
        _parse(OLDER)
    assert f"(memo format {MEMO_FORMAT_VERSION})" in caplog.text


# ── Clear failures ────────────────────────────────────────────────────────────


def test_missing_period_fails():
    text = _text(CURRENT).replace("Abrechnungszeitraum", "Zeitraum")
    with pytest.raises(ParseError, match="statement period"):
        parse_text(text)


def test_two_periods_fail():
    text = _text(CURRENT).replace(
        "\f", "\fAbrechnungszeitraum vom 03.03.31 bis 02.04.31\n"
    )
    with pytest.raises(ParseError, match="more than one period"):
        parse_text(text)


def test_period_ending_before_it_starts_fails():
    text = _text(CURRENT).replace(
        "vom 03.02.31 bis 02.03.31", "vom 03.04.31 bis 02.03.31"
    )
    with pytest.raises(ParseError, match="ends before it starts"):
        parse_text(text)


def test_invalid_period_date_fails():
    text = _text(CURRENT).replace("vom 03.02.31", "vom 31.02.31")
    with pytest.raises(ParseError, match="not a valid date"):
        parse_text(text)


def test_missing_balance_summary_fails():
    text = _text(CURRENT).replace("Saldo der letzten", "Saldo")
    with pytest.raises(ParseError, match="balance summary not found"):
        parse_text(text)


def test_balance_summary_that_does_not_add_up_fails():
    text = _replace(_text(CURRENT), "446,63     ", "446,64     ")
    with pytest.raises(ParseError, match="does not add up"):
        parse_text(text)


def test_credits_marked_cr_in_the_summary_fail():
    text = re.sub(r"300,00(\s+)\+", r"300,00 CR\1+", _text(CURRENT))
    with pytest.raises(ParseError, match="marked CR"):
        parse_text(text)


def test_rows_that_do_not_match_the_totals_fail():
    # The section still adds up, the statement's totals do not.
    text = re.sub(r"(ZURÜCKERSTATTET\s+)50,00", r"\g<1>51,00", _text(OLDER))
    text = re.sub(r"(Saldo sonstige Transaktionen\s+)50,00", r"\g<1>51,00", text)
    with pytest.raises(ParseError, match="do not add up to the statement's totals"):
        parse_text(text)


def test_unreadable_row_fails():
    text = _replace(_text(CURRENT), "  4,50\n", "  4.50\n")
    with pytest.raises(ParseError, match="transaction row cannot be read"):
        parse_text(text)


def test_amount_column_other_than_eur_fails():
    text = _text(CURRENT).replace("Betrag EUR", "Betrag USD")
    with pytest.raises(ParseError, match="amount column"):
        parse_text(text)


def test_section_subtotal_mismatch_fails():
    text = re.sub(
        r"(Saldo sonstige Transaktionen\s+)50,00", r"\g<1>51,00", _text(OLDER)
    )
    with pytest.raises(ParseError, match="subtotal is 51.00"):
        parse_text(text)


def test_malformed_period_fails():
    text = _replace(_text(OLDER), "bis 04.07.30", "bis 04.07.309")
    with pytest.raises(ParseError, match="period cannot be read"):
        parse_text(text)


def test_amount_outside_the_eur_column_fails():
    # The row's only amount stands in the foreign-currency column.
    text = re.sub(
        r"(EXAMPLE BOOKSHOP\s+MUSTERSTADT)\s+12,00",
        r"\1" + " " * 60 + "12,00",
        _text(CURRENT),
    )
    with pytest.raises(ParseError, match="no amount under 'Betrag EUR'"):
        parse_text(text)


def test_unreadable_subtotal_fails():
    text = re.sub(r"(MAX MUSTERMANN\s+)5,00", r"\g<1>5.00", _text(OLDER))
    with pytest.raises(ParseError, match="subtotal cannot be read"):
        parse_text(text)


def test_credit_marker_gutschrift_on_the_row_itself():
    text = re.sub(
        r"(EXAMPLE SHOP.*50,00)\n\s+GUTSCHRIFT\n", r"\1  GUTSCHRIFT\n", _text(CURRENT)
    )
    assert "50,00  GUTSCHRIFT" in text
    stmt = parse_text(text)
    assert (stmt.lines[5].amount, stmt.lines[5].trntype) == (Decimal("50.00"), "CREDIT")


def test_extra_amount_right_of_the_eur_amount_fails():
    text = re.sub(r"(EXAMPLE BOOKSHOP.*12,00)\n", r"\1   9,99\n", _text(CURRENT))
    with pytest.raises(ParseError, match="more than one amount under 'Betrag EUR'"):
        parse_text(text)


def test_subtotal_that_is_not_a_number_fails():
    text = re.sub(r"(MAX MUSTERMANN\s+)5,00", r"\g<1>?,??", _text(OLDER))
    with pytest.raises(ParseError, match="subtotal cannot be read"):
        parse_text(text)


def test_card_section_without_its_card_number_fails():
    text = _replace(_text(CURRENT), " Karten-Nr. xxxx-xxxxxx-00002\n", "")
    with pytest.raises(ParseError, match="card section has no card number"):
        parse_text(text)


def test_supplementary_card_foreign_currency_memo_order():
    text = re.sub(
        r"(EXAMPLE BOOKSHOP\s+MUSTERSTADT)(\s+)(12,00)",
        lambda m: m.group(1)
        + "  "
        + "10.00".rjust(len(m.group(2)) - 2 - 15)
        + " " * 15
        + m.group(3),
        _text(CURRENT),
    )
    book = parse_text(text).lines[-1]
    assert book.memo == "Karten-Nr. xxxx-xxxxxx-00002 | Fremdwährung 10.00"


def test_pages_with_different_statement_dates_fail():
    page1, page2 = _text(CURRENT).split("\f")
    page2 = re.sub(r"(xxxx-xxxxxx-00000\s+)02\.03\.31", r"\g<1>02.02.31", page2)
    with pytest.raises(ParseError, match="2 different statement dates"):
        parse_text(page1 + "\f" + page2)


def test_subtotal_marked_gutschrift_is_a_credit():
    text = re.sub(
        r"(MAX MUSTERMANN\s+5,00\n)(\s+)CR\n", r"\1\2GUTSCHRIFT\n", _text(OLDER)
    )
    assert "GUTSCHRIFT" in text
    assert len(parse_text(text).lines) == 4


def test_period_with_text_before_the_label_fails():
    text = _replace(_text(OLDER), " Abrechnungszeitraum", " Alter Abrechnungszeitraum")
    with pytest.raises(ParseError, match="statement period"):
        parse_text(text)


def test_cr_in_the_details_column_is_text():
    text = _replace(_text(OLDER), "Rueckgabe Nr: 0000", "Rueckgabe Nr: 0000  CR")
    text = re.sub(r"(EXAMPLE SHOP.*15,00)\n\s+CR\n", r"\1  CR\n", text)
    refund = parse_text(text).lines[2]
    assert refund.memo == "Rueckgabe Nr: 0000 CR Filiale: 0"


def test_dates_at_the_start_of_an_indented_detail_line_are_text():
    text = _replace(_text(CURRENT), "Flugstrecke: AAA - BBB", "26.02  28.02  AAA - BBB")
    airline = parse_text(text).lines[6]
    assert airline.memo.endswith("| 26.02 28.02 AAA - BBB")


def test_stray_text_before_a_subtotal_fails():
    text = re.sub(r"(ERIKA MUSTERMANN\s+)(\s{3})12,00", r"\1?  12,00", _text(CURRENT))
    with pytest.raises(ParseError, match="subtotal cannot be read"):
        parse_text(text)


def test_invalid_header_date_fails():
    text = _text(OLDER).replace("              04.07.30", "              31.02.30")
    with pytest.raises(ParseError, match="not a valid date"):
        parse_text(text)


def test_credit_marker_below_a_detail_line():
    text = re.sub(
        r"(EXAMPLE SHOP.*50,00\n)(\s+GUTSCHRIFT\n)",
        r"\1" + " " * 35 + "Rueckgabe Nr: 0000\n" + r"\2",
        _text(CURRENT),
    )
    refund = parse_text(text).lines[5]
    assert (refund.amount, refund.memo) == (Decimal("50.00"), "Rueckgabe Nr: 0000")


def test_row_date_indented_under_its_heading():
    text = _replace(
        _text(CURRENT), " 01.02             02.02", "    01.02          02.02"
    )
    assert len(parse_text(text).lines) == 9


def test_cr_left_of_the_amount_column_below_a_subtotal_is_not_its_marker():
    text = re.sub(
        r"(Saldo sonstige Transaktionen\s+50,00\n)",
        r"\1" + " " * 40 + "CR\n",
        _text(OLDER),
    )
    assert len(parse_text(text).lines) == 4


def test_issuer_name_in_the_details_does_not_end_the_rows():
    text = _replace(
        _text(OLDER),
        " Saldo sonstige",
        " " * 35 + "American Express Services Europe Limited\n Saldo sonstige",
    )
    payout = parse_text(text).lines[3]
    assert payout.memo == "American Express Services Europe Limited"


def test_text_file_that_is_not_utf8_fails_clearly(tmp_path):
    path = tmp_path / "statement.txt"
    path.write_bytes(_text(CURRENT).encode("cp1252"))
    with pytest.raises(ParseError, match="not UTF-8 text"):
        AmexParser(str(path)).parse()


def test_missing_text_file_fails_clearly(tmp_path):
    with pytest.raises(ParseError, match="cannot be read"):
        AmexParser(str(tmp_path / "missing.txt")).parse()


def test_missing_pdftotext_fails_clearly(monkeypatch, tmp_path):
    def missing(*args, **kwargs):
        raise FileNotFoundError("pdftotext")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(ParseError, match="install poppler-utils"):
        AmexParser(str(tmp_path / "statement.pdf")).parse()


def test_unreadable_pdf_fails_clearly(tmp_path):
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext not installed")
    bad = tmp_path / "statement.pdf"
    bad.write_bytes(b"not a pdf")
    with pytest.raises(ParseError, match="could not be read as a PDF"):
        AmexParser(str(bad)).parse()


# ── PDF ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [CURRENT, OLDER], ids=["current", "older"])
def test_synthetic_pdf_converts_like_its_text(path, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "0")
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext not installed")
    pdf = tmp_path / "statement.pdf"
    pdf.write_bytes(text_to_pdf(_text(path)))
    from_pdf = AmexParser(str(pdf)).parse()
    from_text = _parse(path)
    assert OfxWriter(from_pdf).toxml() == OfxWriter(from_text).toxml()
